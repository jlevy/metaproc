---
title: "Architecture: RunPool"
description: Local agent process manager with adaptive concurrency and host coordination
author: metaproc team
status: Approved
---
# RunPool Design

Module-level notes, including using RunPool as a library, are in
[`runpool/README.md`](../runpool/README.md).

**Date:** 2026-04-06 (last updated 2026-12-20) **Status:** Approved

RunPool is Metaproc’s local agent process manager.
It owns subprocess lifecycle, adaptive concurrency, host-level coordination, health
telemetry, event logs, and kill coordination for local runs.
It does not own process DAG planning, prompt generation, domain workflows, item rosters,
auth policy, or result schemas.

Module-local docs are code navigation, not a second copy of the design.

## Design Goals

RunPool should let local Metaproc runs use available hardware without making the host
unusable. The target behavior is:

- use realistic concurrency ceilings instead of permanently low caps
- ramp up when host health is normal
- hold steady under moderate pressure
- reduce quickly under high or critical memory pressure
- make every resource decision visible in structured logs
- recover cleanly after sleep, killed orchestrators, or interrupted runs
- work on modern macOS and Linux hosts, and fail clearly on unsupported telemetry

Two issues must remain separate:

- **Memory safety:** do not drive the machine into active swap thrash or severe
  pressure.
- **Host coordination:** multiple RunPool parents on the same machine must not multiply
  local agent fan-out beyond the host’s intended ceiling.

Disk pressure is related but distinct.
Swap files and large logs can consume disk, but low disk is not itself memory pressure.
RunPool logs disk headroom and likely causes so operators can see whether swap growth,
active logs, or ordinary disk usage is involved.

## Boundary

RunPool owns:

- launching prepared subprocesses through a launch backend
- tracking active processes, descendants, RSS, logs, exits, stalls, timeouts, and kills
- adaptive concurrency for one pool
- host admission for aggregate local agent process slots
- system-health sampling for memory, swap growth, and disk headroom
- `runpool-status.yaml`, `events.jsonl`, and `health.jsonl` (full schemas in
  [artifact-catalog.md](artifact-catalog.md))
- scale overrides and kill/drain sentinels

Metaproc orchestration owns:

- process DAG traversal and dependency resolution
- process-spec parsing and validation
- execution-profile selection
- adapter, prompt, auth, and environment construction
- retry policy and output validation
- cloud worker topology
- domain playbooks, item rosters, source-health policy, and result rollups

The interface should stay narrow: orchestration prepares `ProcessConfig` values, RunPool
returns `ProcessResult` values, and operator commands read structured status and event
streams.

The local launch backend is also the lifecycle primitive for a scalar agent process.
`run-process` uses `launch_and_supervise` rather than constructing another pool or
subprocess supervisor.
This helper does not provide adaptive concurrency, scheduling, or host admission; those
remain with the run context and the existing RunPool and host-slot layers.
It only preserves one launch ownership invariant: completion, cancellation, or timeout
does not return until any late launch has been collected, its process group has exited
(with `SIGKILL` escalation for stubborn descendants), and its log-filter thread has
flushed.

`PreparedLaunch.env` is either `None` (inherit the parent environment) or the complete
child environment. The local backend never merges the parent back into an explicit
mapping; doing so would undo credential scrubbing.
Each local handle records the leader identity and a bounded set of live descendants.
Cleanup also discovers members of the isolated group after leader exit, but accepts only
members created during that launch.
It rechecks exact process identities before every signal, preventing a delayed poll from
signalling a recycled process group.

Backend poll failures become terminal accounting events before the error reaches the
submitter. Backend kill failures are logged without aborting the rest of shutdown, so
RunPool continues killing siblings and closes its monitors and logs.
Log-filter joins run off the orchestration event loop.
RunPool owns each submission from enqueue through terminal cleanup.
Forced shutdown cancels and drains work waiting on quota, pool capacity, host admission,
or backend launch as well as already-running work; a queued submission cannot launch
after the pool has closed.
The drain is bounded, and terminal status, events, health state, and log closure still
run if a backend cleanup task does not return in time.

## Current Telemetry

RunPool samples resource health on `pressure_check_interval_s` and records component
levels in both event and health logs:

| Component | Current source | Use |
| --- | --- | --- |
| macOS memory | `vm_stat` free/inactive/purgeable, `sysctl hw.memsize` | Required memory headroom budget |
| macOS memory alarm | `sysctl kern.memorystatus_level` | Alarm only; counts active pages, so never a budget |
| macOS swap | `sysctl vm.swapusage` | Absolute swap visibility and swap-growth deltas |
| Linux memory | `/proc/meminfo` `MemTotal` and `MemAvailable` | Required memory headroom signal |
| Linux swap | `/proc/meminfo` `SwapTotal` and `SwapFree` | Absolute swap visibility and swap-growth deltas |
| Linux PSI | `/proc/pressure/memory`, when present | Optional stall-pressure refinement |
| Disk | `shutil.disk_usage()` for the run/log path | Diagnostic headroom and cause labeling |

Unsupported or broken required telemetry should be treated as a host setup error, not as
a reason to invent a safe-looking default.
Current code raises for unsupported OS families or missing required fields.
Windows is not supported.

### macOS

Apple documents Activity Monitor memory pressure as a composite of free memory, swap
rate, wired memory, and file cache.
That matches the design rule here: current memory pressure and active swap growth matter
more than absolute swap already allocated.

The counters behind this section, with kernel citations and reproduction commands, are
in
[memory-accounting-reference.md](https://github.com/jlevy/metaproc/blob/main/docs/memory-accounting-reference.md).

RunPool budgets from `vm_stat` reclaimable pages, free plus inactive plus purgeable,
scaled by the page size that `vm_stat` reports rather than an assumed one.
`kern.memorystatus_level` is read alongside it and carried on the reading as
`alarm_pct`, but it never sizes anything.

That split is deliberate and the distinction is easy to lose.
The gauge is defined in XNU as `AVAILABLE_NON_COMPRESSED_MEMORY`, which is active plus
inactive plus free plus speculative, so it counts every other process’s live working set
as though it were available.
On a 34 GB host it read 48% while reclaimable memory stood at 22.6%, a factor of 2.1,
and it stays high until the compressor has already grown.
Sized from the gauge, that host reads NORMAL and keeps ramping; sized from reclaimable
pages it reads ELEVATED and holds.
It remains a serviceable alarm and is a dangerous budget.

The app-level Apple API also exposes normal, warning, and critical memory-pressure
events through Dispatch memory-pressure sources; if `kern.memorystatus_level` stops
being reliable on supported macOS versions, the replacement should preserve the same
normal/elevated/high/critical contract and fail clearly when unavailable.

Operational rule: large `Swap Used` after a prior pressure event is not by itself proof
that the host is currently unsafe.
Positive swap growth over recent RunPool samples is the active pressure signal.

### Linux

RunPool uses `MemAvailable / MemTotal` from `/proc/meminfo` as the baseline memory
headroom signal. Linux man-pages describe `MemAvailable` as the estimate of memory
available for starting applications without swapping.

When `/proc/pressure/memory` exists, RunPool also reads PSI. Kernel PSI reports recent
stall percentages over 10, 60, and 300 second windows and is intended for dynamic
workload management under resource contention.
PSI should refine memory pressure; it does not replace required `MemAvailable` and swap
counters.

Future Linux work should add cgroup-aware readings for containerized workers when
Metaproc runs under cgroup limits that differ materially from host limits.

## Swap Policy

RunPool records two swap signals:

- `swap_used_gb`: absolute currently allocated swap
- `swap_delta_gb_per_min`: positive growth rate since the previous sample

The concurrency controller should react to active swap growth, not absolute swap alone.
Absolute swap is still useful context because:

- it explains why disk free space can be low after a pressure incident
- it helps operators decide whether a reboot or cleanup would reset the host baseline
- it provides a ceiling-risk signal when available disk is already scarce

Current swap-growth classification uses the growth rate as a fraction of physical RAM:

| Swap growth per minute | Level |
| --- | --- |
| `<= 0` or below 1 percent of RAM | `normal` |
| at least 1 percent of RAM | `elevated` |
| at least 3 percent of RAM | `high` |
| at least 10 percent of RAM | `critical` |

This keeps stale macOS swap allocation from permanently throttling runs while still
responding quickly when the host is actively paging.

## Disk Policy

RunPool logs disk free space and `disk_pressure_cause` for diagnosis:

- `swap_growth`: low disk while swap is actively growing
- `swap_reserve_high`: absolute swap is high enough to explain low free space
- `active_logs`: active agent logs are large enough to matter
- `low_disk_unknown`: low free space without a clear RunPool-local cause
- `none`: disk headroom is normal

Current status snapshots expose `level`, the worst of the memory and swap levels used by
the adaptive controller, alongside the diagnostic `disk_level`. Disk pressure does not
change pool capacity.
Operators should inspect `memory_level`, `swap_level`, and `disk_level` separately
before drawing conclusions.
CLI preflight checks disk headroom against its configured minimum before execution.
That check is separate from the running pool and is not a per-launch disk reservation.

Log compaction and compression are Metaproc log utilities, not RunPool scheduling
policy. RunPool should keep producing structured logs that compress and read back
cleanly; compression should remain safe to run ad hoc and safe to run automatically on
inactive large logs.

## Adaptive Concurrency

RunPool uses a local adaptive semaphore.
The pool has a ceiling (`max_concurrency`), a current capacity, a memory ceiling, a
provider ceiling, and an operator cap.
Effective capacity is the most restrictive live ceiling.
The normal operating model is a reasonably high launch ceiling with automatic downshift
and recovery. A low operator cap is an explicit temporary intervention, not the default
safety model.

Startup concurrency defaults to a memory-budget estimate:

```text
initial = available_memory * initial_memory_budget_fraction
          / estimated_process_rss_bytes
```

Current pressure actions use the worst of memory headroom and swap growth:

| Level | Action |
| --- | --- |
| `normal` | Ramp up after sustained healthy readings |
| `elevated` | Hold current capacity |
| `high` | Reduce memory ceiling by at least 25 percent |
| `critical` | Reduce memory ceiling by at least 50 percent |

Reductions are non-preemptive today: running subprocesses are not killed solely because
capacity falls below active count.
The cap takes effect as processes exit and slots are released.
RunPool does not kill active work solely because of system pressure.

Provider pressure is separate from memory pressure.
Bursts of provider rate-limit failures reduce the provider ceiling, and provider
recovery can raise it again after clear samples.

A single per-minute quota refusal, from a scalar or a mapped agent step, cuts the
provider ceiling to half the current capacity at once, with no burst threshold and no
floor above `min_concurrency`. By the time an agent CLI reports quota exhaustion it has
usually spent minutes in its own internal retries, so one report is already a sustained
signal. One saturation episode still surfaces as several failures, because every process
admitted under the old ceiling can fail after the cut.
A failure therefore cuts again only when its process was admitted after the latest cut,
which means the lowered ceiling was itself too high; the others only hold recovery.
The pool stamps that admission when the process takes a pool slot, before any host-slot
wait or launch, so a slow launch or a late report cannot move it.
A refusal that no pool slot admitted, such as a pre-launch failure, only holds recovery.
Provider recovery resumes at the ordinary ramp once `quota_backoff_hold_s` (300 seconds
by default) passes without another quota refusal.
Each response is logged as a `quota_backoff` event with `action: cut` or `action: hold`,
and a cut that changes capacity also logs `concurrency_adjust` with reason
`quota_backoff`. Manual mode (`pool override --mode manual`) freezes both governors, so
there a refusal is logged with `action: ignored` and the provider ceiling stays where
the operator left it.

Other failures classified `quota_exhausted` (a daily, monthly, or billing cap, a capped
credential, or unrelated text such as `Disk quota exceeded`) say nothing about
concurrency and leave the provider ceiling alone.
One with a named reset time pauses submissions until that time passes.

The refused item itself retries, at most `MAX_QUOTA_RETRIES_DEFAULT` (3) times and at
least `QUOTA_RETRY_MIN_BACKOFF_S` (60 seconds) apart, inside the step’s declared
`max_retries`. Each retry is a full agent session that spends the CLI’s own internal
retries again, so under the default policy an item that keeps meeting the refusal stops
after four sessions and ends `retryable`, and the step’s spend-cap worst case
(`1 + max_retries`) still bounds it.

Operator caps are an emergency brake and local testing tool.
They are useful when a live run is already harming host stability, but they should be
cleared after the incident with `uv run metaproc pool override <run-dir> --clear`.
Leaving a low override in run state pins future pools below the dynamic ceiling and
defeats adaptive recovery.

**Operator cap selection.** The operator cap is a hand-set ceiling.
Choose it from the execution profile’s measured process-tree RSS, host capacity, and
other concurrent workloads, then let the memory and provider ceilings govern within it.
A low operator cap silently caps
`effective_target = min(memory_ceiling, provider_ceiling, operator_cap)` even when the
adaptive controller would have allowed more, increasing wall-clock time.
Per-adapter memory profiles shift with CLI version, model, and active count (see §
“Per-adapter RSS benchmarks”), so remeasure before raising a profile or host cap.

### Client State Is Part of a Memory Profile

An agent CLI does not have one memory cost.
The same client, prompt, model, and repository can differ by gigabytes depending on how
much local state the client reads at startup, so a per-adapter estimate is only valid
for a stated state regime.

Gemini is the case that forced this distinction.
Gemini CLI runs session-retention cleanup as an un-awaited background task during
startup, and before it knows which sessions are expired it enumerates the project’s
saved conversations and parses every one of them through a single unbounded
`Promise.all`. Against an accumulated project bucket that turns a roughly 0.4 GB process
tree into 5 GB or more for the same short prompt.
Several agents starting together multiply it, which is how a host becomes unstable
during the startup phase rather than at steady state.

The adapter therefore ships `general.sessionRetention.enabled: false` in its Gemini
native settings, which makes cleanup return before it enumerates anything.
Two consequences follow.
Gemini no longer prunes its own `chats/` and `tool-outputs/` directories, so bounded
retention is an external operation and those directories grow until something else trims
them. Under the default private Gemini home they are removed with the home when the
Metaproc process exits normally, and left in `TMPDIR` when it is killed; under
`workspace` scope they accumulate in the operator’s `~/.gemini`. And the low Gemini
memory estimate is only meaningful while the guard is in place: an operator who
re-enables retention through `native_settings` is choosing the high-spike regime and
should raise the profile’s estimate to match.

Two mitigations that look plausible are not.
A V8 heap cap converts the spike into a startup crash after the host has already
absorbed the allocation, and a per-run working directory only selects a fresh state
bucket that then accumulates in turn.

The guard is Gemini-specific, and so is the evidence for it.
Matched one-shot probes of Claude Code, Codex CLI, and Pi under the same conditions
found no comparable startup cost, and stored history did not predict one: Claude Code
carried roughly 1.5 GB of project history and Codex roughly 6.4 GB active plus 10 GB
archived, yet neither read its full history during startup, while Gemini’s peak came
from one specific unbounded access path rather than from Node.js or JSONL storage in
general. No equivalent setting is shipped for the other adapters because no equivalent
problem has been measured in them.
The general rule above still holds: an estimate is valid only for a stated state regime,
so a client whose startup access pattern changes needs a fresh profile rather than the
assumption that this finding generalizes.

### What Survives a Resume

`scale-state.yaml` carries the governor’s state between runs, and the two ceilings in it
are treated differently on purpose.

`provider_ceiling` is restored.
Provider pressure is a property of the run and the account, so a resume that reopens at
full width against an API that was rate-limiting a minute ago has learned nothing.
It is discarded only when the saved state shows the pressure is stale: no recent rate
limits, no pending retries, no quota hold still running, and a prior operator cap below
the current `max_concurrency`. The hold itself is not restored, so after a resume
provider recovery starts at once.

`memory_ceiling` is never restored.
It describes the host, and the host is free to have changed completely since the state
was written. A ceiling of 79 earned on a quiet machine says nothing about a machine that
now has headroom for three processes, and restoring it is the burst-on-resume shape
behind earlier host crashes: measured on a 34 GB host, a saved ceiling of 79 against a
fresh estimate of 3 is 118 GB of intent on 34 GB of RAM. The pool enforces whatever
ceiling it holds, faithfully and immediately, so nothing downstream catches an
over-large one.

Every run therefore opens at the fresh estimate and re-earns its ceiling by ramping.
That costs a ramp, which is fast, and it composes correctly with a resume: processes
still in flight are consuming memory that the fresh reading has by definition already
counted.

### Several Execution Profiles in One Run

`run-process` owns one RunPool per local run, and every agent leaf submits to it, scalar
or mapped, including leaves inside composite and mapped scopes.
Steps can pin different execution profiles, so the pool may serve several.
The first leaf to reach it sizes the pool from that leaf’s profile:
`max_concurrency_hint` lowers the ceiling, `host_max_concurrency` sets the host-slot
limit, and `estimated_process_rss_bytes` with `initial_memory_budget_fraction` set the
startup estimate described above.

A leaf on another profile joins the same pool as another lane when those four values
resolve equal to the sizing profile’s: the ceiling after the hint, the host-slot limit,
the process estimate, and the budget fraction (`estimated_process_rss_mb: 250` equals
`estimated_process_rss_bytes: 262144000`). Lanes add identity and counters, not
admission: every lane shares the one semaphore and its memory, provider, and operator
ceilings. `lanes` in `runpool-status.yaml` and `metaproc pool status` list every profile
the pool serves, while `concurrency_plan` names the profile that sized it.

A profile whose values differ is refused, and its step fails with an error naming each
differing value for both profiles.
The pool computes its estimate and ceiling once and keeps no per-lane resource
accounting, so it has no way to honor a second estimate after it has started.
Accepting one would let a heavier profile fill capacity sized for a lighter one.
Align the profiles’ resources, or run those steps as separate runs.
Which profile sizes the pool can vary between launches when leaves start concurrently;
because acceptance requires equality, the outcome does not.

## Host Coordination

Per-pool `max_concurrency` is not enough when an operator starts several local Metaproc
runs. Multiple small pools can overcommit the same laptop even if each pool’s individual
cap looks conservative.

Local agent launches use disk-backed host admission.
Every pooled launch acquires its slot inside RunPool, after pool admission and before
the process starts, so a held slot always corresponds to a running process.
A local agent leaf with no run-owned pool acquires an outer scalar-path gate around its
launch instead. The default namespace is shared by local agent profiles:

```text
~/.metaproc/runpool/host-slots/local-agents/slot-N/
```

Each slot is staged with a complete `lease.json` (recording the owner PID and start
time, the host name, machine id, boot-session id, Linux PID and time namespaces, and
instance id (`owner_instance_id`, `null` unless the deployment sets one) that the
liveness rule below compares, and the label, pool id, limit, and timestamps) and
published atomically to `slot-<id>` in one `os.rename` syscall.
Pool-owned admission also records the launched child identity inside `lease.json` via a
pinned directory descriptor; the outer scalar path records only the owner.
Stale reclamation judges the recorded process identities by that rule (with a grace
period before reclaiming a dead owner’s lease whose child PID has not yet been recorded)
and quarantines proven-dead slots in one syscall via
`os.rename(slot_dir, .slot-<id>.stale-<token>)` so concurrent reclaimers or late
releases cannot evict a successor.
Release takes the same path: the owner renames its own slot to
`.slot-<id>.stale-<token>` before removing it.
A surviving child is protected only when its identity was recorded.

Next to the slots, the namespace directory holds short-lived sidecars, all named after
their slot: `.slot-<id>.stage-<token>` (a slot being published),
`.slot-<id>.stale-<token>` (a released or quarantined slot), `.slot-<id>.clean-<id>` (a
sidecar being deleted, or a guard being written), and `.slot-<id>.guard-<id>` (a file
that protects a tombstone while a reclaimer or a releaser still needs it).
Tombstones are kept for `max(300, acquire_timeout + 300)` seconds, so a delayed actor
still finds them, and are then pruned by later acquisitions.
A `.clean-` file older than that is removed whatever it holds, since nothing reads a
guard before its rename.
A guard whose process is proven dead is removed, and one whose process cannot be judged
(another host or PID namespace) keeps protecting its tombstone.
A torn guard (empty, not JSON, or not a JSON object) blocks pruning until it is older
than the retention period, then it is removed.
One that cannot be read, or that is a JSON object in a format this version does not
read, blocks pruning until an operator deletes it.
Each torn, unreadable, or unrecognized guard is logged once per process.
Because POSIX `rename(non_empty_dir, empty_dir)` replaces an empty target directory, do
not mix pre-v2 bare-`mkdir` launchers concurrently with v2 launchers against the same
host-slot namespace during an upgrade.

A pool configured to fail open, which is how `run-process` configures its run-owned
pool, and the outer scalar path both wait 60 seconds and then launch without a lease:
each logs the admission failure and records `host_admission_denied` with
`decision: bypass` and `waited_s`. Any other pool propagates the timeout or admission
error. Each gate scans only the slot prefix below its own resolved limit, so this
mechanism is an aggregate count ceiling only for admitted launches whose launchers
resolve the same limit.
It is not a host-wide memory reservation.

The limits resolve as follows; `METAPROC_HOST_MAX_LOCAL_AGENTS` lowers every result and
never raises one:

| Launcher | Limit when `resources.host_max_concurrency` is unset |
| --- | --- |
| `run-parallel` or `run-process` fan-out pool | That pool’s `max_concurrency` |
| `run-process` agent leaf under the run-owned pool | That pool’s `max_concurrency`: `--max-concurrency` or `METAPROC_DEFAULT_MAX_CONCURRENCY` (200 when neither is set), lowered by `max_concurrency_hint` |
| Agent leaf without a run-owned pool | 4 |

An explicit `resources.host_max_concurrency` replaces the default in every row,
including a value above the pool ceiling.
A slot is held only while its process runs, so leaves queued behind the pool’s adaptive
capacity or a hinted ceiling hold none.
The run-owned pool resolves one limit for every lane it serves, and refuses a profile
whose resolved limit differs.

No daemon is required; a later acquisition reclaims a slot once its owner and its
recorded child are proven dead.
Host slots, orchestrator leases, and directory locks judge an owner by one rule, the one
strif’s `mkdir_locking` applies to the owners of its locks:

- **Current boot.** An owner is probed by PID and start time only when its record names
  this host name, machine id, boot-session id, Linux PID namespace, and Linux time
  namespace, and `/proc` belongs to the reader’s own PID namespace.
  It is dead when its PID is gone or now names a process that started later.
  A PID that `/proc` hides from the reader (`hidepid=2`) is confirmed with
  `kill(pid, 0)`, a process the reader cannot inspect is alive, and on Linux a
  thread-group leader that exited while its other threads run is alive.
  Process identity is the start time in clock ticks since boot on Linux, which is
  comparable only within one time namespace, and the kernel’s stored start time on
  macOS, so a wall-clock step never makes a live holder look dead.
- **Earlier boot.** An owner is dead without a probe when its record names this host
  name, which must be non-empty and not generic (`localhost` and its variants, or
  `(none)`, the Linux kernel’s default), this machine id, and this PID namespace, which
  on Linux must be the initial one (`pid:[4026531836]`, the host’s own), with a
  boot-session id other than the current one.
  Both boot-session ids must be in the kernel’s own form (a lower-case hyphenated UUID
  on Linux, an upper-case one on macOS): the same boot written another way proves
  nothing. So a slot that a host process held when the machine went down is reclaimed
  after a reboot.
- **Instance id.** When the deployment sets strif’s `STRIF_LOCK_INSTANCE_ID`, every
  record carries it (`owner_instance_id` in `lease.json` and the orchestrator lease,
  `instance_id` in a guard), and an invalid value fails before anything is written.
  A record under the reader’s own id is judged without its host name and machine id, and
  is dead without a probe when it names another exact boot-session id or another PID
  namespace: an earlier run of the reader’s instance, which by strif’s
  [Instance IDs](https://github.com/jlevy/strif/blob/1e8555e365b7ab6d8020053a06229a0e16dad9ad/docs/mkdir-lock-reference.md#instance-ids)
  contract has ended. Without that id on both sides, the rules above apply.
  The field is optional within the record formats: a version that predates it ignores it
  and judges the record by host name and machine id, which fails closed.
- Anything else is **unknown**, and an unknown owner is never reclaimed automatically.

The recorded machine id is a keyed hash of `/etc/machine-id` (Linux) or the hardware
UUID (macOS), never the identifier itself.
It is derived exactly as strif’s `mkdir_lock` derives its `machine_id`, so both record
the same value on one machine.

The rule has limits:

- It assumes that machines sharing a slot directory (a home directory on a shared mount,
  or `METAPROC_AUTH_POOL_LOCK_DIR`) never share both a host name and a machine id.
  Machines cloned from one image without regenerating `/etc/machine-id` break it: each
  would take the other’s live slots and locks for leftovers of an earlier boot.
  Give each clone its own machine id (`systemd-machine-id-setup`) or host name.
  A process that runs in the initial PID namespace but reads an image’s machine id (a
  container started with the host’s PID namespace, as with `--pid=host`) is such a clone
  too. Snapshot-cloned VMs (microVM snapshots, instant clones, CRIU restores) can share a
  boot-session id as well, and are then in each other’s current-boot scope.
  For a lease from an earlier boot, the orchestrator lease does not rely on this: it
  takes such a lease over only once its heartbeat has also expired, and it treats a
  lease from an earlier run of its instance the same way.
  A slot has no heartbeat, since its record is written only at acquisition and when a
  child is recorded, so its age cannot tell a live holder from a dead boot.
- It assumes that the boot-session id is the kernel’s. A container shown a private boot
  id that shares the host’s PID namespace would look like an earlier boot; one with its
  own PID namespace, the usual case, is safe, because the rule requires the initial PID
  namespace.
- **Without an instance id, containers never reclaim across a reboot.** A container
  reads its image’s machine id, not its host’s, and an image that installed `systemd` or
  `dbus` ships one, so every container from that image has the same machine id on every
  host; its host name is often fixed too (`--hostname`, a StatefulSet pod name).
  On Linux the earlier-boot rule therefore applies only in the initial PID namespace:
  every boot’s initial namespace has the same fixed number (`pid:[4026531836]`), while
  any other namespace is numbered when it is created, from numbers the kernel recycles,
  so an equal number on another boot or host proves nothing.
  A container, an LXC or `systemd-nspawn` system container, or a WSL2 distribution never
  reclaims a slot or lock across a reboot of its host, and a restarted container never
  reclaims its previous run’s, unless the deployment sets an instance id (above):
  otherwise an operator clears the slot (Clearing Stuck Host Slots in the operator
  reference) and releases the lock by its token (Clearing Stuck Locks).
  Its orchestrator lease is still taken over once the heartbeat has expired.
  Within one boot, a container’s dead holders are reclaimed as usual, because the boot
  id differs on every other host.
  Processes that share a PID namespace but read different machine ids (containers in a
  pod with `shareProcessNamespace`, a `--pid=host` tool and its host) are outside each
  other’s scope, so neither reclaims the other’s dead slots or locks, which fails
  closed.
- These owners stay unknown after a reboot and need manual cleanup: one on another host;
  one in a container or a WSL2 distribution without an instance id; one on a machine
  with a generic host name, without a machine id, or whose machine id changed; and one
  on a platform without an exact boot-session id.
  For a slot, the operator reference (Clearing Stuck Host Slots) describes the cleanup;
  a lock is released by its token, never deleted (Clearing Stuck Locks).
  An orchestrator lease needs none: an owner the reader cannot judge loses its lease
  once its heartbeat has expired.
  An owner in another time namespace than the reader, or seen through a `/proc` mounted
  from another PID namespace, is unknown too.
- A slot held by a metaproc v0.7.0 process records no scope fields.
  It is probed by PID and wall-clock start time, as v0.7.0 did, so a clock step during
  an upgrade can still make its holder look dead.

A slot whose directory is empty or holds only an unfinished lease temp file, or whose
`lease.json` is empty, not a JSON object, or without a token, is reclaimed once it is 10
minutes old: this version never publishes such a record, so it was left by a writer that
died, for example by power loss before the data reached disk, or a v0.7.0 launcher
killed while writing its lease.
A slot whose owner cannot be proven dead, or whose record cannot be read (an I/O or
permission error, a symlink, an unexpected entry), is never reclaimed automatically.
`metaproc pool host-slots` lists it as `unknown` or `unreadable`, and the operator
reference (Clearing Stuck Host Slots) describes how to remove it.
Process-tree inspection is supporting evidence only; the slot directory is the
coordination primitive.

Execution profiles can set `resources.host_max_concurrency` to bound their slot range.
Raising it should be based on observed RSS, memory level, swap growth, and wall-clock
needs, with the admission limitations above taken into account.

## Locking Primitive

RunPool host coordination uses atomic 1-syscall directory publication (`os.rename` of a
populated staging directory onto the lock or slot path) as its locking primitive.
A held slot is a directory containing `lease.json`, which describes the owner, child
process, timestamps, and stale-reclaim evidence.

Use the existing directory-lock helpers and patterns for RunPool and RunPool-adjacent
coordination. Do not introduce `flock(2)`, `fcntl.flock`, `fcntl.lockf`, `filelock`,
`portalocker`, or other kernel-state file-locking libraries in this subsystem.

This rule exists because the coordination surface must work on local disks and shared
filesystems such as NFS, Filestore, and SMB:

- Atomic directory publication is the visible state transition.
  Either the populated directory exists or it does not, and the lease metadata remains
  inspectable after process death.
- Kernel-held advisory locks can disappear after client or process failure in ways the
  application cannot inspect, which makes stale-state recovery harder to reason about.
- `flock` and `fcntl` semantics differ across platforms and filesystems.
  They are a common agent suggestion, but they are not the RunPool locking primitive.

The reusable mutex is strif’s `mkdir_lock` (`mkdir_lock/v1.0`: a directory holding
`lock_info.json`, with fail-closed dead-owner reclaim; see the
[strif reference](https://github.com/jlevy/strif/blob/1e8555e365b7ab6d8020053a06229a0e16dad9ad/docs/mkdir-lock-reference.md)).
`host_admission.py` owns the RunPool slot lease format because it tracks both owner and
launched child PIDs with process start-time evidence and an unrecorded-child grace
period.

## Visibility Contract

Every substantial local run should make these views useful without raw log tailing:

```bash
uv run metaproc status <run-dir>
uv run metaproc stats <run-dir> --json
uv run metaproc pool status <run-dir>
uv run metaproc pool events <run-dir> --summary
uv run metaproc pool events <run-dir> --type pressure_check --summary
uv run metaproc pool health <run-dir> --summary
uv run metaproc pool host-slots
uv run metaproc pool concurrency-timeline <run-dir>
uv run metaproc trace --extract <run-dir>
uv run metaproc trace --health <run-dir>
```

`health.jsonl` is the primary incident log for resource questions.
It should include:

- aggregate level plus component levels
- available memory percentage
- total RAM when available
- absolute swap and swap growth
- disk free, disk level, and disk pressure cause
- current capacity, effective target, and bottleneck
- active count, active RSS, active peak RSS, and active log bytes

`pool host-slots` is the supported live view for the disk-backed host admission gate.
Operators should use it instead of ad hoc reads of
`~/.metaproc/runpool/host-slots/.../lease.json`.

Readers must handle `.jsonl` and its compressed forms (`.jsonl.gz`, `.jsonl.zst`)
transparently. Historical status files from before a new telemetry field existed should
remain readable for operator commands; new writers should still fail loudly if required
live telemetry cannot be collected.

## Operational Rules

- Use one planned dispatch when possible; avoid many unrelated shell launches for the
  same host unless host admission is known to cover them.
- Treat `max_concurrency` as a ceiling.
  Too low wastes the host and can make daily runs miss wall-clock deadlines.
- Set profile and host ceilings from measured process-tree RSS and host headroom, then
  let the adaptive memory and provider ceilings govern within those bounds.
- Use `pool override --cap` only for explicit temporary interventions, and clear it once
  host health is stable.
- Treat sustained `elevated` memory as a hold state, not an automatic collapse to one
  worker.
- Treat `high` or `critical` memory, or fast positive swap growth, as a reason to reduce
  quickly.
- Treat high absolute swap as context, not proof of current pressure.
- Treat low disk as a separate incident.
  Determine whether the cause is swap growth, active logs, or unrelated disk use before
  changing memory policy.
- Use `metaproc kill` or pool drain/override commands, not ad hoc PID killing.
- Resume interrupted runs with the same `RUN_ID` so completed artifacts are reused and
  orphaned running markers can be reconciled.

## Module Map

| Module | Responsibility |
| --- | --- |
| `pool.py` | Pool manager, adaptive controller, health sampling, status writes |
| `backend.py` | Launch backend protocol and local subprocess backend |
| `host_admission.py` | Disk-backed local launch slots and lease ownership |
| `scalar_admission.py` | Best-effort admission for direct scalar agent launches |
| `concurrency.py` | Structured concurrency-plan provenance (`ConcurrencyPlan` model) |
| `events.py` | Append-only JSONL event writer for pool events |
| `event_models.py` | Typed pool event schemas |
| `event_reader.py` | Shared JSONL reader for pool event files |
| `process_events.py` | Append-only JSONL event writer for DAG lifecycle events |
| `process_event_models.py` | Typed process/step/item event schemas |
| `status.py` | Pydantic status models and atomic status I/O |
| `kill.py` | External kill/drain protocol |
| `monitor.py` | Process-health helpers |
| `semaphore.py` | Adaptive concurrency primitive |
| `mock_backend.py` | Deterministic backend for tests |
| `registry.py` | Backend registration and resolution |

`metaproc.osutils.memory_pressure` is currently outside `metaproc.runpool` because other
commands can use it.
If RunPool is extracted into a standalone package, the telemetry module should move with
it.

## Testing Rules

RunPool tests should be deterministic by default:

- use `tmp_path` for status and log files
- use `MockBackend` or short local subprocesses
- avoid historical `runs/local` artifacts in CI
- validate historical-artifact compatibility with small synthetic fixtures
- mock macOS `sysctl` and `vm_stat`, Linux `/proc/meminfo`, and Linux PSI inputs
- gate live historical smoke tests behind explicit environment variables

End-to-end analysis-arb tests should include a RunPool status check that verifies
component levels, swap growth, and active count are visible before and after a fan-out.

## Per-Adapter RSS Benchmarks (macOS, 2026-05-23)

Measurements taken during a 2026-05-25 production ensemble batch on macOS 25.2.0, Apple
Silicon, 32 GB RAM. Methodology: read `active_rss_bytes` from
`runpool/steps/*/health.jsonl` and divide by `active_count` to get per-process-tree RSS
at 10s sample intervals.
This includes all `psutil.children(recursive=True)` per
`src/metaproc/runpool/backend.py` lines 350-358.

**These are RSS figures, and RSS is the wrong metric on this platform.** It errs in both
directions at once: it excludes compressed pages, so it understates each process, and it
counts shared binary and library text once per process, so summing it across a fan-out
overstates. The two errors are independent, so a correction factor does not exist.
A live process measured while writing
[memory-accounting-reference.md](https://github.com/jlevy/metaproc/blob/main/docs/memory-accounting-reference.md)
read 58.4 MB RSS against a 91 MB `phys_footprint`, and its peak footprint was 361 MB
against a 91 MB steady state.

Treat the recommended values below as a floor rather than a measurement.
They are almost certainly low for the compression reason, and by an amount that grows
with how much the host is compressing, which is exactly when the number matters.
Re-measure against `phys_footprint` before trusting any of them for sizing; that work is
tracked with the per-process cost row in the reference.

| Adapter | Old `estimated_process_rss_mb` | Observed P50 | Observed P95 | Recommended | Sample size |
| --- | ---: | ---: | ---: | ---: | --- |
| `claude-opus` | 1536 | 384 MB | 748 MB | **500** | 5,714 samples, 1-8 concurrent, 3 days |
| `claude-sonnet` | 1536 | (same binary as `claude-opus`) | (same) | **500** | — |
| `pi-glm5` | 768 | 176 MB | 989 MB | **500** | 3,324 samples, 1-7 concurrent, 3 days |
| `codex-gpt55` | 4096 | 33 MB (idle) | 53 MB (idle) | **no change** | idle snapshots only; needs active-run telemetry |

**Concurrency impact**: at `kern.memorystatus_level=44` (typical desktop), 32 GB RAM,
`budget_fraction=0.25`, the formula
`initial = (32 × 0.44 × 0.25 × 1024) // estimated_process_rss_mb` gives:

| Adapter | Old initial concurrency | With 500 MB estimate |
| --- | --- | --- |
| `claude-opus` | 2 | 7 |
| `claude-sonnet` | 2 | 7 |
| `pi-glm5` | 4 | 7 |

**Caveats**:

- The naive 1.5× P95 = 1122 MB for `claude-opus` is inflated by single-process samples
  where `active_count=1`. At `active≥3`, P95 drops to 530-641 MB. 500 MB sits at ~1.3×
  P95 in the multi-process regime, which is where concurrency decisions matter.
- The `active=1` P95 of 1303 MB for `pi-glm5` is a single-process spike, likely heavy
  I/O buffering. At `active≥4`, P95 drops to 629-635 MB. The adaptive controller still
  ratchets down under genuine pressure; the estimator need not prevent every possible
  overcommit.
- The idle `ps -o rss` snapshot of the bare claude binary shows ~87 MB. That is the
  **root process only** and excludes the child-process tree that runs Bash, fetch, MCP
  servers, and the agent’s tool subprocesses.
  Use the health jsonl per-tree value (380+ MB) for the estimator.
- **macOS-only measurement.** Linux measurement requires a separate sampling pass on a
  representative host.
  Per the macOS section above, `kern.memorystatus_level` already accounts for inactive
  (reclaimable) pages, so the estimator does not need to add an inactive-page heuristic
  on top.

This closes the prior Open Design Item “Build a stable benchmark for Codex and Claude
RSS by profile and model” for the Claude and pi-cli adapters on macOS. The `codex-gpt55`
and Linux benchmarks remain open.

## References

- [Apple Activity Monitor User Guide: memory usage](https://support.apple.com/guide/activity-monitor/view-memory-usage-actmntr1004/mac)
- [Apple Dispatch memory-pressure source](https://developer.apple.com/documentation/dispatch/dispatch_source_type_memorypressure)
- [Linux proc_meminfo(5)](https://www.man7.org/linux/man-pages/man5/proc_meminfo.5.html)
- [Linux kernel PSI documentation](https://www.kernel.org/doc/html/v6.10/accounting/psi.html)

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
