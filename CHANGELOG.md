# Changelog

All notable user-facing changes are recorded here.

This project uses [Semantic Versioning](https://semver.org/) while it is in the 0.x
development series.

## [Unreleased][unreleased]

### Added

- **Agent, code and composite steps can repeat in the same workspace.** Set
  `repeat.max_iterations`, `repeat.max_duration_s`, or an absolute `repeat.deadline`. A
  repeated child process can retry a failed review without rerunning its writer.
  Use `repeat.condition` to select between a single pass and a loop.
  Use `preserve_outputs` to save a file before the next pass overwrites it.
  An optional `until` output can end the loop early with a JSON boolean `done`. Retries
  keep the same iteration number, and a resume continues from the last validated pass.
  Downstream steps wait for the loop to finish.
  See
  [sequential iterations](src/metaproc/docs/metaproc-design.md#sequential-iterations).
- **Code handlers can report the model calls they make.**
  `StepContext.record_usage(provider=, product=, model=, input_tokens=, output_tokens=, ...)`
  appends a `UsageEvent` under the step and item to the run’s resource ledger, so a
  handler that calls a model API directly shows its tokens and list cost in
  `resource-usage-summary.md` instead of nothing.
  `StepContext.attempt` and `StepContext.item_key` give the attempt number and the
  fan-out item key.
- **A resume re-runs a mapped code item whose inputs changed under the same key.** Each
  completed item of a mapped `mode: code` step records `item_inputs` in its
  `result.yaml`: a digest of its bound fields and a SHA-256 of each declared input file.
  An item whose digests differ re-runs, and the rest are reused.
  Items completed by an earlier release keep key-based reuse until they run again.
- **A restarted container can reclaim its own locks and host slots.** Set strif’s
  `STRIF_LOCK_INSTANCE_ID` for every Metaproc process to an id that at most one live run
  uses at a time, such as a StatefulSet pod name.
  A lock or slot recorded under the same id in another boot or PID namespace is then
  reclaimed as an earlier run’s; an orchestrator lease from such a run is still taken
  over only once its heartbeat has expired.
  Read strif’s
  [Instance IDs](https://github.com/jlevy/strif/blob/1e8555e365b7ab6d8020053a06229a0e16dad9ad/docs/mkdir-lock-reference.md#instance-ids)
  contract first: if two live runs share an id, one can take the other’s locks.
  Unset keeps the stricter default, and a blank value or an unexpanded `$(NAME)`
  reference fails with `ValueError` before anything is written; `metaproc status`,
  `pulse` and `pool host-slots` instead warn once and judge records as if it were unset.
  Agents that Metaproc launches never inherit the id, since their tools may run in their
  own PID namespace. Leases and slots record the id as `owner_instance_id`; see
  [Instance IDs](src/metaproc/docs/metaproc-operator-reference.md#instance-ids).

### Changed

- **Leases, host slots and directory locks reclaim an owner only when it is proven
  dead.** One rule, the one strif’s `mkdir_lock` applies, judges every owner: by PID and
  recorded start (clock ticks on Linux, so a wall-clock step never makes a live owner
  look dead) when the record names this host, machine id, boot, PID namespace and time
  namespace, and as dead without a probe after a reboot of the same machine in its
  initial PID namespace (a lease from an earlier boot is still taken over only once its
  heartbeat has expired).
  Any other owner is unknown and is never reclaimed automatically: a slot or lock left
  on another host, in a container, or by an unreadable record stays until an operator
  clears it (see
  [Clearing Stuck Host Slots](src/metaproc/docs/metaproc-operator-reference.md#clearing-stuck-host-slots)
  and
  [Clearing Stuck Locks](src/metaproc/docs/metaproc-operator-reference.md#clearing-stuck-locks)),
  and an orchestrator lease is taken over once its heartbeat expires.
  Machines that share a run, lock or slot directory must not share both a host name and
  a machine id; give cloned machines their own `/etc/machine-id`. `metaproc kill`
  reports `remote_orchestrator` for a lease from another host, machine, boot or
  namespace, `already_exited` when the orchestrator is gone, and `unverified_owner`
  (exit 1) when the PID’s process cannot be verified as the recorded one; `--force`
  sends `SIGKILL` to such a process anyway.
  `metaproc pool host-slots` lists slots as `unknown` or `unreadable`, and its `--json`
  output gives `null` for `owner_alive` or `child_alive` that cannot be judged.
  An orchestrator that loses its lease to another process stops instead of writing over
  the new owner’s run status.
- **Directory locks now come from strif, and upgrading from v0.7.0 is not rolling.**
  Metaproc’s own lock module, `metaproc.io.mkdir_lock`, is removed; import `mkdir_lock`,
  `acquire_mkdir_lock`, `release_mkdir_lock`, `MkdirLock` and `LockTimeoutError` from
  `strif` (4.0 or later) instead.
  A held lock is now a directory holding `lock_info.json` (format `mkdir_lock/v1.0`)
  that names its holder’s host, PID and token, where v0.7.0 held a bare empty directory.
  The two formats do not exclude each other: an upgraded process takes a live v0.7.0
  lock at once, and a v0.7.0 process waiting on a new lock older than 60 seconds
  busy-spins past its own timeout.
  Stop every Metaproc process that shares a run directory, `~/.metaproc/auth-pool/locks`
  (or `METAPROC_AUTH_POOL_LOCK_DIR`), the local credential pool’s directory or a Gemini
  workspace `.gemini/` directory, then upgrade them together.
  Empty lock directories left by v0.7.0 need no cleanup.
  A lock whose holder cannot be proven dead, such as one held on another host or by a
  preempted VM, is released with `strif.release_mkdir_lock(lock_path, token=...)` using
  the token of the holder you checked, from the timeout error or read once from
  `<lock>/lock_info.json` before the check, never read again at release time;
  [Clearing Stuck Locks](src/metaproc/docs/metaproc-operator-reference.md#clearing-stuck-locks)
  gives a command that runs it from a shell, from a directory only you can write.
  Deployments that ran unreleased development builds may also have `owner.json` or
  `.owner/` inside lock directories, and `.<name>.stage-*`, `.<name>.stale-*`,
  `.<name>.clean-*` or `.<name>.guard-*` entries beside them; strif never reclaims or
  prunes these, so remove them while no Metaproc process is running.
  A `with` block whose lock another process released or reclaimed now fails with
  `LockLostError` on exit instead of continuing silently.
  A timeout’s `holder_state` says whether the lock is busy (`running`, `contended`),
  held by a holder that could not be proven dead (`unknown`: busy elsewhere, such as on
  another host, or stuck), or stuck (`dead`, `invalid`): the Vehicle B fan-out hint now
  appears for a busy label, and for an `unknown` one on the condition that its holder is
  a live dispatch, and `metaproc resume-daemon` warns once about a checkpoint whose lock
  no running process holds, where it skipped it silently on every scan.
  See [Directory Locks](src/metaproc/docs/arch-file-io-utilities.md#directory-locks).
- **New timestamped run IDs carry a six-digit sub-second fraction.** The run ID that
  `metaproc run-process` allocates when none is given now looks like
  `run-20261220T095210Z.211663.2tb0riz0f5`, where v0.7.0’s fraction had ten digits, and
  a `RUN_ID_TEMPLATE` that uses `{timestamped_uid}` gets six digits too.
  IDs with ten digits stay valid; scripts that match run IDs should accept both.
- **`metaproc kill` signals a pool’s processes only once it has verified them.** A pool
  now records its own host, machine id, boot, namespaces and start in
  `runpool-status.yaml` (`owner`), and each running process’s start, and `metaproc kill`
  checks them before it signals a PID, as it already did for the orchestrator lease.
  After a crash or a reboot, a PID that a newer process holds is reported as
  `already_exited` and left alone, and a pool from another host or an earlier boot is
  not signaled. A status file written by an earlier release records no starts, so its
  processes are reported as `unverified_owner` and the command exits 1; check them, then
  use `--force`. `metaproc kill` also refuses a `.state/`, status file or lease that is
  a symbolic link, and, without `--force`, a status file or lease owned by a user other
  than the run directory’s owner, or a process (reported as `foreign_owner`, exit 1)
  that runs as a user other than the record’s owner.
  On the way to the run directory it follows only symbolic links that root or the caller
  owns, and it clears a lease only through the `.state/` it opened, and only a lease
  with a token. On Linux it pins each verified process, the lease owner included, with a
  pidfd and signals it through that pidfd, and on Linux 6.9 and later its process group
  too; older kernels signal the group by number after checking the pinned process.
  Its summary counts only the processes it signaled, and it exits 1 when a signal is
  refused (`permission_denied`). With `--force`, it also stops the workers of a pool
  process that is gone whose recorded start matches; a worker without one is reported as
  `unverified_owner` and left alone.
  A record that names an out-of-range PID or cannot be parsed, or a `.state/` that
  cannot be written, is reported as an error, also in JSON. A lease that cannot be
  cleared after its owner stopped, for example because the lease lock is not free, is
  reported in the result (`lease_error`). Control characters in recorded host names and
  labels are printed escaped.
  See [Stopping Runs](src/metaproc/docs/metaproc-operator-reference.md#stopping-runs).

### Fixed

- **A declared `for_each.retry` now retries transient code-handler failures.** A mapped
  code item whose handler raised, or whose command failed, with a rate limit, a
  per-minute quota refusal, a 5xx, a timeout, or a connection reset is re-attempted
  under the step’s budget.
  The classifier reads HTTP statuses and transport error types from the exception and
  its chained causes, not only the message, so SDK errors such as google-genai’s
  `ClientError` with `code=429` are recognized.
  Hard quotas, authentication and billing refusals, other handler exceptions, and bare
  nonzero exits still fail on the first attempt.
- **Tool resource-event streams are counted.**
  `.logs/tools/<tool>/resource-events.jsonl` is read as typed resource events instead of
  being parsed as an agent session log and reported unmeasured.
- **A `collect:` input without a `path:` is rejected when the spec is parsed**, as is
  `require:` on an input that does not collect.
  Before, it passed `metaproc plan` and failed only when the consumer was dispatched,
  after the whole upstream fan-out had run.
- **HTTP client request logs no longer reach the console at INFO.** Metaproc’s
  entrypoints hold the `httpx` and `httpcore` loggers at WARNING unless a level was set
  on them, so a handler’s API calls do not print request URLs, which for Vertex AI name
  the GCP project.

## [0.7.0][] - 2026-11-22

### Changed

- **Agent CLI pins move to current releases.** The adapters now pin Claude Code 2.1.325
  (from 2.1.234), Codex 0.166.0 (from 0.147.0), Gemini CLI 0.66.0 (from 0.59.0) and Pi
  1.5.2 (from 0.84.2). Codex and Gemini CLI are the newest releases outside the 14-day
  cool-off. Claude Code and Pi were adopted inside it under reviewed, recorded exemptions
  because Claude Fable 5.2 needs Claude Code 2.1.321 and Pi 1.5.1; see
  [supply-chain security](SUPPLY-CHAIN-SECURITY.md#audited-third-party-cool-off-exceptions).
  Rebuild any image that installs these CLIs.
  Pi installs keep the release-age gate on its unshrinkwrapped third-party dependencies:
  `npm install -g --ignore-scripts --min-release-age=14 '--min-release-age-exclude=@earendil-works/*' @earendil-works/pi-coding-agent@1.5.2`.
- **The model catalog is reviewed against current provider evidence (2026-11-18).**
  Newly accepted: Claude `claude-fable-5-2`, `claude-opus-5-5`, `claude-sonnet-5-5` and
  `claude-haiku-5-5`; OpenAI `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-sol`,
  `gpt-6.1-terra`, `gpt-6-sol` and `gpt-6-luna`; Google `gemini-4-argon`,
  `gemini-4-carbon`, `gemini-4-hydrogen` and `gemini-4-neon`; Vertex MaaS `glm-5.2-maas`
  and `deepseek-v4.1-flash-maas`; DeepSeek `deepseek-flash`; Moonshot `kimi-k3` and
  `kimi-k3.1-pro`, plus `kimi-k3.1-pro-highspeed` on the direct Moonshot route.
  Live tool-call probes passed for all four new Claude IDs on the Anthropic route,
  GPT-6.2 Astra, GPT-6.2 Sol, GPT-6.1 Sol and GPT-6 Luna on the Codex API-key route, and
  Gemini 4 Argon, Carbon and Hydrogen on the Gemini API-key route.
  A Codex ChatGPT sign-in tool-call probe also passed with GPT-6.1 Sol selected.
  Direct Vertex generation probes returned the requested IDs for Gemini 3.6 Flash,
  Gemini 4 Hydrogen and Gemini 4 Neon, and all three completed Gemini CLI file-read tool
  probes on that route.
  GPT-6.1 Terra and GPT-6 Sol remain unverified.
- **Model validation keeps exact routes.** In Gemini CLI, explicit selection of
  `gemini-3.7-flash`, `gemini-3.5-flash`, `gemini-3.1-flash-lite`,
  `gemini-3-flash-preview`, `gemini-3-pro-preview`, `gemini-3.1-flash-lite-preview`, and
  `auto-gemini-3` fails validation.
  Codex rejects `gpt-5.4`, `gpt-5.4-mini`, and `gpt-5.3-codex-spark`. Pi rejects the
  retired `deepseek-v4-flash` alias and the six Vertex MaaS models Google retired on
  2026-10-21. Gemini CLI 0.62.0 and later send `gemini-3.5-flash` and `gemini-3-flash`
  as `gemini-3.8-flash`, so those IDs could no longer be served as requested.
  Pi keeps exact Vertex access to `gemini-3.7-flash`, `gemini-3.5-flash`,
  `gemini-3.1-flash-lite`, and `gemini-3-flash-preview` through `google-vertex`.
  `gemini-3.6-flash` remains available through the Gemini API and in active Vertex
  projects. Vertex blocked new and inactive projects on 2026-11-19 and schedules the
  shutdown for 2027-01-28. Gemini 3.7 Flash also retires on Vertex on 2027-01-28.
- **Default models move, by recorded decision.** The codex-cli default changes from
  `gpt-5.5`, which Codex retired for ChatGPT sign-in on 2026-10-14, to `gpt-6.1-sol`.
  The claude-code-cli default stays the alias `opus` and the pi-cli default the alias
  `sonnet`, but on the new pins they resolve to Opus 5.5 and Sonnet 5.5 (from Opus 5 and
  Sonnet 5); `haiku` and `fable` move to Haiku 5.5 and Fable 5.2.
- **Shipped execution profiles follow the catalog.** New profiles: `gemini-hydrogen`
  (the recommended Flash-class lane), `gemini-argon`, `gemini-carbon`, `gemini-neon`,
  `pi-gemini-hydrogen`, `pi-glm52`, `codex-gpt61` and `pi-gpt61`. The `gemini-flash-36`
  and `pi-gemini-flash` profiles keep their exact Vertex model pins.
  The Gemini CLI `gemini-flash` profile was removed because the CLI rewrites its model
  ID. `pi-glm5` was removed after Vertex retired its model on 2026-10-21.
  `gemini-flash-38` is demoted to experimental.
  `codex-gpt55` and `pi-gpt55` remain for API-key runs.
- **Codex permission modes pass approval values the CLI accepts.** `acceptEdits` and
  `plan` now pass `-a on-request`; Codex removed `on-failure` in 0.143.0 and `untrusted`
  in 0.149.0. An explicit `approval_policy: on-failure` or `untrusted` still validates
  and is sent as `on-request` with a warning.
  `codex exec` forces approval `never` in headless mode, so run behavior is unchanged;
  the sandbox carries each mode’s policy.
- **Gemini runs use static model resolution and the intended thinking level.** Metaproc
  now writes `experimental.dynamicModelConfiguration: false`, because in 0.66.0 the
  dynamic path sends an explicit `gemini-3.1-pro-preview` as `-customtools` under
  API-key auth. The thinking-level override, which matched a field that only ever holds
  sub-agent names and so never applied, now sets `HIGH` for every chat model, including
  Gemini 4 and 3.6 Flash.
- **Pi runs keep their tool isolation.** The adapter passes `--no-mcp`, because Pi 1.x
  enables built-in MCP, codemode and tool-search extensions, and sets `PI_TELEMETRY=0`.
  The packaged Pi model data, which GCP dispatch installs on workers, turns off 1.5.1’s
  default Anthropic message threads and no longer overrides models Pi ships natively,
  which had zeroed their cost and dropped their thinking maps.
  Local runs read the operator’s own `~/.pi/agent/models.json`, so threads stay on there
  unless the operator turns them off; an operator overlay merged at dispatch still wins
  for any provider entry it defines, so remove stale `openai`, `deepseek` or
  `vertex-maas` entries from it.
  Existing cloud runs see Pi’s native limits for these models: the
  `gemini-3.1-pro-preview-customtools` context window drops from 2,097,152 to the
  documented 1,048,576, and DeepSeek requests move to Pi’s built-in provider.
- **Claude debug capture passes `--debug-file` alone.** The `-d api` that preceded it
  never filtered the log; the filtering form would drop the API error lines the failure
  classifier reads.
- **`auth-check --assert-model` reports what each CLI can prove.** Gemini assertions
  require an exact billed model, or for an alias one of the models Gemini CLI 0.66.0
  resolves it to; a substring no longer passes a `-customtools` result for
  `gemini-3.1-pro-preview`. Codex 0.166.0 reports no served model, so the Codex check
  reads the requested model from the session rollout and says so.
  With no rollout (plain or `.jsonl.zst`) and no legacy preamble, the Codex assertion
  now fails as not verifiable instead of passing on its own `-m`.
- **Pricing is refreshed against primary provider pages.** Rows are added for every
  newly accepted model, `gemini-3.6-flash` moves to its introductory rate, DeepSeek
  direct rows move to peak rates, and the direct Moonshot Pi rows apply Moonshot’s
  five-minute cache-write rates.
  Rows for retired models stay as labelled historical rows so earlier runs still price.

### Fixed

- **RunPool keeps ownership of cancelled subprocesses through cleanup.** When a
  cancelled submission and pool shutdown overlap, the pool gives the first cancellation
  time to clean up a child that is starting or already running.
  The hard shutdown deadline still applies.
- **Resume keeps the artifact namespace across a default-model move.** A run now records
  the adapter defaults its derived artifact namespaces compare against
  (`namespace_default_models` in `run-config.yaml`), and a resume derives against them.
  A run created before this release with
  `--variant codex-cli --adapter-config model=gpt-5.5`, or a codex step with an explicit
  `model: gpt-5.5`, keeps its `codex-cli` namespace and its completed steps instead of
  moving to `codex-cli-gpt-5.5` and re-running; the resume warns what a new run would
  derive.
- **A moved default model is recorded on resume.** `run-config.yaml` records
  `default_models`, the model each adapter’s root-process agent steps with no `model:`
  resolved to. A resume that resolves another one records `default_models.<adapter>` as a
  launch-config change and warns that completed steps keep their earlier results (for
  codex-cli runs created before this release, most likely `gpt-5.5`) while steps it runs
  use the new default.
  Nothing is refused or re-run.
- **Runs on removed built-in execution profiles still resume.** A run that recorded
  `gemini-flash` or `pi-glm5` is rebuilt from the profile’s former definition:
  `metaproc status` shows its plan, and a resume warns and reuses completed steps.
  Where the adapter can no longer serve the profile’s exact model, the resume is refused
  with the retirement, the successor and the exact override (`--variant <successor>`, or
  `--variant <name> --adapter-config model=<successor model>` to keep the namespace).
  A fresh launch naming a removed profile is refused with its successor.
- **Removed model IDs say why.** Rejecting a model ID dropped from the catalog on
  2026-11-18, at command construction or in adapter config validation, now names the
  retirement and its replacement, for example `deepseek-v4-flash` → `deepseek-flash` or
  `gpt-5.4` → `gpt-6.1-sol`.
- **Codex runs with only `OPENAI_API_KEY` authenticate.** `codex exec` reads an API key
  only from `CODEX_API_KEY`, so such runs failed with HTTP 401. The adapter now passes
  the key under that name when no stored Codex login exists under a file-backed
  credential store; a stored ChatGPT login keeps precedence and subscription billing.
  The bridge is skipped, with an INFO log, when `CODEX_ACCESS_TOKEN` is set or any Codex
  config layer selects a non-file credential store, and it is decided again when a
  step’s `env` changes `CODEX_HOME` or a Codex key.
- **Real ChatGPT `auth.json` files are accepted.** Codex writes `auth_mode` at the top
  level, while Metaproc read only `tokens.auth_mode`, so `auth push`, `codex-auth push`
  and `CODEX_CREDS_JSON` bootstrap rejected real login files.
  Both shapes are accepted.
- **Codex cache writes are counted.** Usage now records `cache_write_input_tokens` as
  cache writes rather than uncached input; a pricing row without a cache-write rate
  prices them at its input rate, as before.
- **Pi’s packaged provider keys are references, not literals.** Pi has treated a bare
  `apiKey` string as the key itself since 0.77, so cloud workers on the packaged
  `openai`, `deepseek` and `moonshot` routes sent the variable name and got HTTP 401.
  GCP dispatch also rewrites such values in an operator’s `models.json` overlay.
- **Gemini alias requests are no longer refused.** A run that requested `flash`,
  `flash-lite`, `pro` or `auto` was refused because usage is keyed by the resolved
  model; results are now checked against the alias’s 0.66.0 resolutions, and concrete
  IDs stay strict.
- **Pooled Claude runs ignore ambient Anthropic profile and federation credentials.**
  `ANTHROPIC_PROFILE`, `ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID` and
  the Workload Identity Federation token, service-account and workspace variables are
  unset before a slot launches; Claude Code ranks them above stored `/login`
  credentials.
- **Gemini workspace-scope relaunches survive the upgrade.** Relaunching a
  `native_settings_scope: workspace` run started by v0.6.1 or earlier replaces
  Metaproc’s stale defaults in `.gemini/settings.json` with a warning naming the keys,
  where the changed defaults used to make every relaunch refuse; operator-authored
  settings are still never overwritten.
- **The `vertex` and `bedrock` pi-cli provider names are replaced.** Neither was ever a
  Pi provider ID, so they failed at run time; use `google-vertex` or `amazon-bedrock`.

## [0.6.1][] - 2026-11-17

### Fixed

- **Runpool charts draw on first open.** Since v0.4.0 the Charts view never requested
  the host’s on-demand `chart` bundle, so unless another view had already loaded
  Chart.js the run summary appeared over the host’s “Charts are unavailable” notice.
  The view now requests the bundle alongside its data.
- **The Stats view finds the run behind a nested runpool log.** Since v0.2.0 it took the
  run directory from `.logs/<file>` only, so `.logs/runpool/events.jsonl` and step or
  worker logs asked the server for stats on the log path and failed.
- **A process graph’s hover card sits under its node.** Since v0.4.0 the plugin passed
  the pointer event where the host’s tooltip takes the anchor element, so the card was
  never placed, and each mouse move over a node raised an error calling a `move()` the
  host does not have.
- **Process graphs read in the dark theme.** The host supplies dark values only for its
  text, surface, and border tokens, so since v0.2.0 step, dependency, and file cards,
  chips, edges, and error panels kept light pastels under light text.
  The plugin now defines their dark values.

## [0.6.0][] - 2026-10-26

### Added

- **A `gcp run` job keeps its console in a file.** With the run-storage mount and the
  shipped wheel, the command runs inside `metaproc.cloud.gcp.gcp_run_console`, which
  appends its output to `<mount>/logs/gcp-run/<job>/console.log` and sends Cloud Logging
  only a start line, a heartbeat a minute and the exit line, alongside the bootstrap
  output from before the wrapper starts.
  A bounded atomic live view in the dispatch bucket pairs the console tail and its
  cursor on each heartbeat.
  A background worker caches the `metaproc status` of each `--watch-run` directory every
  five minutes, so `metaproc gcp logs <job>` and
  `metaproc gcp status <job> --run-status` read the job without mounting the share.
  `--console file` requests the file explicitly; `--console cloud-logging` keeps the
  whole stream in Cloud Logging, which stays the default for `--no-wheel` jobs.
  Live following also stops at terminal Batch state when a final upload is missing.

### Changed

- Validation reports use Softschema 0.9 and include each layer’s actual `execution`
  (`not_run`, `completed`, or `errored`). Built-in model-only checks include the
  `document-enforcement-via-model-only` advisory.
  Execution remains unknown in retained reports without that evidence.
- YAML and frontmatter utilities require frontmatter-format 0.5, whose readers use
  guarded C-parser paths when available and fall back to the pure parser.
  Its writers retain deterministic pure-Python emitters.
- **A mapped composite opens as many item scopes as the run’s ceiling admits.** It used
  to open at most 32 at once whatever `--max-concurrency` said, so a run with a ceiling
  of 80 or 160 never had more than 32 items’ leaves competing for the pool.
  Scopes hold no admission capacity of their own, so they now follow the run’s ceiling,
  with 32 as the floor, and the pool’s memory and provider admission still bound the
  work in flight.

### Fixed

- Frontmatter repair preserves valid flow collections accepted by the guarded reader,
  including URL values that ruamel’s raw C scanner rejects.
- Task status completion times use the accepted durable attempt’s end time, so resuming
  a cached task keeps its state bytes unchanged across clock ticks.
- **Pool status, scale-state, scale-override, and kill-sentinel files are written the
  same with or without ruamel’s C extension.** With `_ruamel_yaml` installed, their safe
  YAML handle switched to libyaml’s emitter, which wraps long values at different
  points. They now dump through `metaproc.io.new_dump_yaml`, a `new_yaml` handle that
  keeps the pure-Python emitter, so the bytes match what a process without the extension
  writes. The supported frontmatter-format release also supplies guarded C-first readers
  and pure-parser fallback; see
  [installation](docs/installation.md#optional-yaml-c-extension).

## [0.5.0][] - 2026-10-21

### Added

- **A run can cap its own spend.** `run-process --max-spend-usd X` sets one cap on the
  run’s measured list cost, shared by every scope and kept for the run’s whole life: it
  is recorded as `max_spend_usd` in `run-config.yaml`, a resume without the flag keeps
  it, and measured spend is carried in `.state/spend-ledger.yaml`
  (`metaproc:SpendLedger/0.1`), so a resume on a host without the earlier logs still
  counts them. A mapped step may declare `spend: {per_item_usd, source, max_attempts}`;
  after reuse picks the actionable items, it refuses to start when the spend already
  measured plus items × attempts × price exceeds the cap, naming the cap that would
  admit it. Mapped composite and code steps also stop starting items once measured spend
  reaches the cap. `for_each.breaker: {max_failure_fraction, min_finished}` stops a
  mapped composite or code step’s dispatch once too large a share of the items it
  finished have failed.
  Running items finish and undispatched items stay pending for a resume.
  A stopped step keeps `state: failed` and gains a `stopped` record in
  `process-status.yaml`; `metaproc status` labels the run `BUDGET-STOPPED` or
  `BREAKER-STOPPED` with a `Stopped:` line per step.
  A process may declare `spend_cap: {required, default_usd}`. Neither the price nor the
  breaker enters a step fingerprint.
- **One nested step or mapped item can be re-run through its parent.**
  `run-process --only <root-step> --only-scope-step <path>` enters a composite child by
  its exact scope path (each composite step and mapped item key, such as
  `depth/ACME/fetch`), verifies that omitted ancestors completed, and re-runs the
  selected step and its descendants while other items, pending ones included, stay
  untouched. Repeat the flag to select several item keys under one mapped composite in
  one bounded batch; a selector naming a mapped item itself runs its whole child and can
  complete that item. `--scope-through-target` runs the target and its prerequisites and
  stops before dependent steps.
  A missing, duplicate, terminal, or differently shaped selection fails rather than
  widening the run, and the selector cannot be combined with `--from`, `--force`,
  `--skip`, `--cloud`, or `--dry-run`. `process-status.yaml` records
  `selected_scope_step` (and `selected_scope_steps` for a batch) with
  `selected_scope_mode`; `metaproc status` shows `SCOPED`, and completion checks do not
  certify the full run until an unrestricted evaluation clears the marker.
- **Agent CLIs’ own session records survive slot teardown.** A pooled Codex or Claude
  attempt points the CLI’s config home into its credential slot, and the slot was
  removed after every attempt along with the CLI’s rollout or transcript.
  Codex rollouts (`.codex/sessions/**/rollout-*.jsonl[.zst]`) and, when a step sets
  `no_session_persistence: false`, Claude project transcripts are now copied to
  `<session-stem>.codex-sessions/` or `<session-stem>.claude-projects/` beside the
  step’s session log under `.logs/native/`, owner-only, before the slot is removed.
  Credential files and symlinks are never copied, a failure is logged without blocking
  teardown, and `compact-logs` leaves these copies alone.
  Adapters opt in through the optional `NativeSessionLogCapable` protocol.
- **Zstandard artifacts, read and written.** Every Metaproc reader that handles
  `.jsonl.gz` also handles `.jsonl.zst`: `metaproc tail`, `status`, `stats`, `trace`,
  the operations summary, and the `metaproc.io` helpers.
  `metaproc gzip-text --codec zstd` writes Zstandard; gzip stays the default, and a run
  directory holding both is ordinary.
  Zstandard comes from the standard library, so no extra dependency is involved.
  Metabrowser is not yet one of those readers: it decodes `.gz` but not `.zst`, so a
  Zstandard transcript opens as binary with no charts in the browser view.
  Keep transcripts on the gzip default where that view matters.
- **Every run writes an operations summary.** Run finalization writes
  `operations-summary.md` (`metaproc.operations:AgentOperationsSummary/v1`) beside
  `resource-usage-summary.md`: real elapsed time, setup, per-stage shares, per-item
  chain running time and barrier wait, step durations, pool concurrency, attempt
  dispositions, agent transcripts, and machine resources.
  A figure the run cannot establish is null with a stated reason.
  A failure while summarizing is logged and never changes the run’s outcome.
  `metaproc operations summary RUN_DIR` builds the same document for a finished run
  without writing (`--write` writes it), and `metaproc operations rollup RUN_DIR...`
  sets runs side by side against a per-item chain-time target, reporting a run whose
  summary does not read as `unreadable` rather than recomputing it.
  A field added under the `v1` contract id is optional on read, so a summary written
  before it still validates.
  A run that executed as a child scope of a larger run is summarized with its nested
  scopes and transcripts, whether read in place or from a copy.
  A run that never reaches finalization — killed by a signal, interrupted between the
  resource and operations finalizers, or with a fold that raised — gets its summary from
  the next `metaproc status` on it, whether or not its resource artifacts also need
  recovering. A list cost that leaves out unpriced models reads `at least` in the summary
  and the rollup.
- **A process input can bind itself to one value for the life of a run.**
  `on_change: new_run` on an entry of a process’s `inputs:` block says the scope that
  resolves the input holds one value for it, because its task state, results, and
  summaries all describe that value.
  The value is recorded in the scope’s `.state/input-bindings.yaml`
  (`metaproc:InputBindings/0.1`) when the scope is first entered, under the input’s
  logical name, and every later entry compares against it before anything is written: a
  `run-process` resume, a composite child scope after `with:` resolution, and `run-step`
  and `run-parallel`. A launch that resolves another value is refused, naming each
  changed input, its recorded and its new value, and the two ways out: the recorded
  value, or a new `RUN_ID`. A renamed `param` alias is not a change.
  Removing the declaration does not erase the promise: a binding is released only at its
  recorded value, and the release, like the adoption of a binding on a run that predates
  it, is recorded as an `input_bindings.<NAME>` launch-config change.
  `on_change` defaults to `record`, which is unchanged behavior: the change is recorded
  as a `launch_config_change` event and the resume continues, which is what a value such
  as the code revision a run launched from wants.
  `new_run` needs a `param`-backed input; a file-backed input is rejected when the spec
  loads, since its contents are outside the launch config and reuse follows them through
  step fingerprints. An `inputs:` entry now rejects a field the model does not declare
  instead of ignoring it.
- **`gemini-3.8-flash` has a list price.** The pricing table records Google’s
  introductory rate through 2026-12-31 ($0.75/M input, $3.75/M output, $0.075/M cached
  input) as its actual price and the standard rate from 2027-01-01 ($1.50, $7.50, $0.15)
  as its list price, so its invocations count toward `list_cost_usd`.

### Changed

- **A damaged or foreign compressed log no longer crashes or loops `metaproc tail`.** A
  truncated or corrupt `.gz` is skipped with one warning instead of raising, and read
  again only once the file changes; a multi-member gzip, whose trailer understates the
  decoded size, is read once instead of being replayed on every poll; a plain log that
  shrinks is replayed with every derived field rebuilt.
  `tail` also discovers `.jsonl.gz` transcripts, so an attempt whose log was compressed
  on close stays visible, and a transcript compacted or compressed while it is followed
  is replayed once under the same attempt, with its usage rebuilt rather than added.
  The line readers behind `trace`, `stats`, `pool`, and `auth usage` warn and stop at a
  damaged compressed transcript, where a corrupt one used to end the read silently and a
  truncated one raised.
- **`metaproc.io` describes compression by codec, not by suffix.** `ArtifactPath` gains
  `codec`, `is_compressed`, and `compression`, and loses `is_gzip`; `disk_size` and
  `logical_size` keep their meaning under every codec.
  A compressed artifact that cannot be decoded raises `ArtifactDecodeError`, an
  `OSError`, so an existing `except OSError` covers it.
  `metaproc.io.gz_io` is now `metaproc.io.artifact_io`, with the codec registry in
  `metaproc.io.compression`; `artifact_sidecar_path` and `ArtifactDecodeError` join the
  curated surface. `gzip_sibling` is `compressed_sibling`, which takes a codec.
  In `metaproc.commands.gzip_text`, `gzip_file` is `compress_file`,
  `SourceChangedDuringGzip` is `SourceChangedDuringCompression`,
  `GzipTextSummary.gzipped` is `compressed`, and both results carry the codec name.
  `metaproc gzip-text` text output names the codec: per-file lines read `gzip:` or
  `zstd:` instead of `gzipped:`, the total reads `N compressed with <codec>`, and the
  skip reason is `already-compressed`. `--level` defaults per codec; gzip’s is still 6.
- **`metaproc.io` names a helper for every write contract.** The curated surface adds
  `atomic_write_text`, `atomic_write_bytes`, `copyfile_atomic`, `copytree_atomic`,
  `temp_output_file`, and `temp_output_dir`, plus `write_secret_text` and
  `SECRET_FILE_MODE` for a file that must never be readable beyond its owner: it creates
  the staged file at `0o600` before the first byte and commits it by rename.
  `metaproc help artifacts` and `metaproc help arch-file-io` name each artifact’s
  contract.
- **Metaproc requires Python 3.14.** The floor rises from 3.12 so that Zstandard support
  comes from the standard library’s `compression.zstd` on every supported interpreter,
  with no optional backend.
  An environment on 3.12 or 3.13 cannot install this release; the previous release
  remains available for it.
  A GCP Batch image whose `/opt/venv` interpreter is older than 3.14 refuses the shipped
  wheel at container bootstrap; `metaproc help cloud-dispatch` describes the ways
  through.
- **A resume records launch-config changes instead of refusing them.** 0.4.1 refused a
  resume whose resolved variables differed from those `run-config.yaml` recorded, and
  one in a different run directory; only the run-directory refusal remains.
  A resume may now change the launch config: any resolved variable, including by adding
  or removing one or through an edited `default:`, the `--step-variant` set,
  `--variant`, `--artifact-namespace`, the execution profiles the plan resolves,
  `--backend`, and the `git_sha` of the checkout it runs from.
  Each change is printed once as a `Resume changes <field>: <old> -> <new>` warning.
  All of one resume’s changes are appended, with their old and new values, as one
  `launch_config_change` event in `.logs/dispatch-config-changes.jsonl`, and
  `run-config.yaml` is then rewritten to hold the values the resume ran with, so
  `metaproc status --steps` and `operations-summary.md` describe the run as it now
  executes. A resume that cannot append to that file stops with an error naming it,
  before any step runs, and nothing about the run changes, its summaries included.
  Launch-config validation still refuses a resume, before anything is recorded, on a
  corrupt `run-config.yaml`; on a process name that differs from the recorded one,
  because every task record’s identity is `<process>/<RUN_ID>`; and on a run directory
  that differs from the recorded one, apart from the two canonical Filestore mount
  roots, because result records are anchored to it and a moved run would re-run every
  step whose outputs sit under `{{run.dir}}`, writing result records the results
  projection cannot accept.
  The last two refusals name the recorded value and the two ways out.
  What re-runs is decided by step fingerprints as before: a value substituted into a
  resolved field such as `env:` re-runs that step and its downstream, while a step that
  binds the value through `with:` or reads it at runtime, as a code handler reads its
  `variables`, is reused with output computed over the old value until
  `--from <step> --force` re-does it.
  A `--from` or `--only` launch refused for unsatisfied ancestors also names the
  `metaproc override <RUN_ID> <step> --process <spec> --satisfied` command that records
  an ancestor as satisfied.
- **The pinned gemini-cli is 0.59.0.** The version check warns when the `gemini` on PATH
  differs from the pin, which moves from 0.55.1. On Vertex AI, 0.59.0 still rewrites
  every model id ending in `flash`, `gemini-3.5-flash` itself excepted, to
  `gemini-3.5-flash` unless `experimental.dynamicModelConfiguration` is on; with the
  settings metaproc writes, a request for `gemini-3.6-flash` is served by
  `gemini-3.6-flash`. Later releases, 0.60.0 among them, are not pinned.
- **Gemini native settings reach the CLI through a private home by default.** The
  adapter wrote its native settings to a file in its temporary directory and named it
  with `GEMINI_CLI_SYSTEM_SETTINGS_PATH`. gemini-cli 0.60.0 and later read a system
  settings file only when it and every directory above it are owned by root and writable
  by neither group nor others, so the CLI skipped that file with a `Security Warning`
  transcript line, and every session ran without session-retention disabled, dynamic
  model configuration, the step’s tool restrictions or the subagent overrides.
  A new `native_settings_scope` adapter key defaults to `user`: each launch gets a
  private Gemini home whose `.gemini/settings.json` holds the resolved native settings,
  and an optional `native_settings_home_template` names a prepared home to copy into it.
  Without a template, the settings, login, hooks, instructions, extensions and MCP
  servers in the operator’s `~/.gemini` no longer apply, so authentication comes from
  the launch environment (`GEMINI_API_KEY`, or `GOOGLE_GENAI_USE_VERTEXAI` with
  `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION`). gemini-cli still finds `.env`
  files by walking up from the working directory and resolves its sandbox policy file
  against the real home, so keep provider keys in the shell environment or the project
  `.env` rather than `~/.gemini/.env`. Each private home has its own project registry,
  so launches no longer contend for a shared one.
  `native_settings_scope: workspace` keeps the operator’s `~/.gemini` and requires
  `working_directory`; `system` is rejected, since the CLI would skip a system file
  Metaproc wrote. `native_settings_scope()` returns the scope a config resolves to.
  `auth-check --live` reports a Gemini config the adapter refuses at launch as a failed
  `invalid adapter configuration` result rather than a traceback that stopped the
  remaining adapters’ checks.
- **A Gemini working directory whose settings override the private home is refused.**
  gemini-cli ranks a trusted working directory’s `.gemini/settings.json` above the
  private home, and every Metaproc launch trusts its working directory, so a file there
  could widen a step’s `tools.core`, re-enable subagents or turn session retention back
  on. Under `user` scope a launch whose working directory sets a setting Metaproc asserts
  to a different value now fails with the file and the keys, as `workspace` scope
  already refused a conflicting file; equal values and other keys pass.
- **A Gemini step’s `env` cannot replace the adapter’s settings variables.** Adapters
  may implement `validate_step_env`, and planning treats a rejected key in an agent
  step’s `env` like a rejected adapter-config key: dropped with a warning, or refused
  under `METAPROC_ADAPTER_STRICT` or across adapter families.
  The Gemini adapter rejects `GEMINI_CLI_SYSTEM_SETTINGS_PATH`,
  `GEMINI_CLI_SYSTEM_DEFAULTS_PATH`, `GEMINI_SYSTEM_MD`, and `GEMINI_CLI_HOME` under
  `user` scope.
- **Gemini auth checks follow gemini-cli’s environment order.** `check_auth` evaluates
  `GOOGLE_GENAI_USE_GCA`, `GOOGLE_GENAI_USE_VERTEXAI` (each exactly `true`),
  `GOOGLE_GEMINI_BASE_URL`, then `GEMINI_API_KEY`, as the CLI does, and reports a
  gateway as `gateway`. Login with Google is ready only when `GOOGLE_CLOUD_ACCESS_TOKEN`
  or `GOOGLE_APPLICATION_CREDENTIALS` supplies a login, and without one a template-less
  `user`-scope launch is refused, unless its settings name an auth type, instead of
  failing authentication or waiting for a browser login.
  `GEMINI_FORCE_ENCRYPTED_FILE_STORAGE` alone does not count, because without a usable
  OS keychain the CLI keeps that login inside the Gemini home.
- **Every executable leaf of a local run shares one adaptive controller.** A local
  `run-process` mapped agent step now submits its items to the run-owned RunPool that
  scalar agent leaves already used, instead of opening a pool of its own, and code
  leaves (scalar and mapped `mode: code`) take permits from the same controller, so
  memory and provider pressure throttle all of them and concurrent mapped steps share
  one `--max-concurrency` ceiling.
  A step’s `for_each.max_concurrency` still bounds that step.
  The pool’s state and events are written once per run, to
  `<run>/.state/runpool-status.yaml` and `<run>/.logs/runpool/`, rather than under
  `.state/steps/<step>/` and `.logs/runpool/steps/<step>/`; `pool status`,
  `pool rollup`, `pool health`, and `pool events` report `Code leaves:` and
  `code_active=` counts (`active_code_count`, `pending_code_count`). Because every
  mapped agent step now joins the run’s pool, the profile-equality rule below applies to
  them: two mapped agent steps on profiles with different pool resources can no longer
  run in one local run.
  `run-parallel` and `--backend gcp-worker` keep their own pools.
- **Code and handler failures record a bounded, redacted cause.** A failed command step
  records `command exit code N` with the tail of its stderr, or of its stdout when
  stderr is empty, and a failed Python handler records its exception type and message,
  each at most twelve lines and 1,200 characters with a `[truncated]` marker, ending
  with the attempt’s `log:` or `traceback:` path.
  Terminal styling and control characters are removed, and framework secrets, declared
  Secret Manager targets, `Bearer`/`Basic` values, credential-shaped `key=value` pairs,
  URL user info, and credential-named environment values of at least eight characters
  are replaced with `[redacted]` first.
  Retry classification reads the full redacted evidence, so a rate-limit line removed by
  clipping still retries and a word such as `quota` in a step id or item key no longer
  makes a transient failure permanent.
  The original output and traceback stay in the task log.
  Handlers can produce the same summary with
  `metaproc.runtime.diagnostics.summarize_diagnostic`.

### Removed

- **`metaproc.engine.fan_in.write_outcome_manifest`**, shipped in 0.4.1, is removed.
  Build and write a fan-in document with `build_outcome_manifest(...).write(...)`.

### Fixed

- **Foreground agent commands clean up their process group, for every adapter.**
  `run-step --wait`, `auth-check --live`, and `probe-tool-use` launch the agent command
  in its own process group and terminate every member still in it on timeout, on an
  interrupt, and on a SIGTERM, SIGHUP or SIGQUIT to Metaproc itself, which the command’s
  own session would otherwise not receive: a Gemini prompt pipeline, Codex’s shell
  wrapper, and a tool subprocess that stayed in the group no longer outlive the command.
  A tool a CLI detached into its own session (Gemini’s and pi’s shell tools do) is
  beyond the group and is left to that CLI’s own signal handling, as before.
  The one path not covered is `run-step --wait` with the pi-cli log filter, which still
  waits on the leader alone.
  A command whose leader has exited while a descendant still holds its output pipe is
  collected, with the output gathered so far, rather than reported as timed out.

- **An agent fan-out inside a composite child records its results.** A mapped agent step
  inside a composite step’s child process composed its task identity from the child
  process’s name, while the child scope recorded every other record under the identity
  its parent derived, so an item that had just succeeded failed its own result write
  with `result does not match latest attempt fields run_id`. Every record in a scope now
  carries the scope’s one identity, and the mismatch error names both values.

- **An output declared `optional` may be absent.** Output validation never read
  `optional`, so a step that legitimately wrote nothing for an optional file or
  directory output failed.
  A missing optional output now passes; a present one is validated as before, and a
  missing required output still fails.

- **`run-process` code step logs are named by attempt id.** A command-backed code step
  captured its output in `process_<UTC seconds>.log`, so two attempts started within one
  second shared a file and the earlier attempt’s error pointed at the later one’s
  output. It now writes `process_<attempt_id>.log`, as `run-step` and `run-parallel`
  already did.

- **Repeated Gemini tool calls are counted separately.** gemini-cli can reuse a tool id
  for a later call once the earlier pair completes, and resource extraction and Gemini
  traces keyed each call by that id alone, so a repeated call merged into the first.
  A later occurrence now gets its own span (`tool-occurrence:<n>:...`); the first keeps
  its existing id, so previously persisted events still deduplicate.

- **A Gemini prompt reaches the CLI through a pipe.** The prompt file was redirected
  into gemini-cli’s standard input as a regular file, which its timed stdin reader can
  queue behind other I/O; it is now streamed through `/bin/cat` into a pipe.
  A missing prompt file stops the launch before the CLI starts, and the CLI’s exit
  status is preserved.

- **Credential files are never readable beyond their owner, even briefly.** Claude’s
  OAuth blob, onboarding marker, and sandbox allowlist, Codex’s `auth.json` and slot
  `config.toml`, and the Gemini adapter’s temporary settings files were written and then
  narrowed to `0o600`, leaving a window at the umask default, and none was written
  atomically. `~/.pi/agent/models.json`, which the GCP container bootstrap writes and
  which can carry a literal provider key from `METAPROC_PI_MODELS_JSON`, was never
  narrowed at all; it is now written `0o600` in a `0o700` directory.
  Each is published through `write_secret_text`. Trace files, RunPool invocation
  sidecars, the committed skill copies, and the `.logs/` copy of a slot’s debug log are
  also published atomically, so a crash leaves the previous file rather than a short one
  that reads as valid.

- **A reset-clock quota failure in a fan-out counts against its retry budget.** An item
  whose quota failure named a reset time was rescheduled after the reset without
  advancing its attempt number, so an item that kept meeting the cap relaunched a paid
  session indefinitely.
  It now keeps the reset-aware wait and stops at the step’s `max_retries`.

- **A file handler in a checkout nested inside another imports its own checkout’s
  code.** While a file handler loaded, every enclosing directory holding
  `pyproject.toml` or `.git` was put on `sys.path` with the outermost first, so a linked
  worktree created inside another checkout imported that checkout’s same-named packages,
  usually an older revision.
  A handler then failed with an `ImportError` for a name its own checkout defines, or
  ran the other revision’s code without any error.
  The roots are now ordered nearest first: the handler’s directory, the process
  directory, then each enclosing project root.
  They stop at the checkout root, the nearest directory holding `.git`, which is the
  same root `ResolvedStep.checkout_root` records.
  Code that exists only in an enclosing checkout is no longer importable from a handler.
  A tree with no `.git` above the process, such as a workspace bundle, still puts every
  enclosing project root on the path, nearest first.
  Within one checkout, a module beside the handler or under a sub-project root now takes
  precedence over a same-named one further out.

- **A provider quota refusal backs the run pool off and retries the item.** An agent
  that exhausted a per-minute quota, such as Gemini CLI on Vertex reporting
  `TPM quota exhausted. No spare capacity is currently available`, failed permanently
  because its message contained `quota`, and a scalar agent step never reported the
  failure to the run pool, so the provider ceiling stayed at full width while sibling
  leaves failed the same way and an operator had to lower the cap and resume by hand.
  A per-minute quota refusal (`tpm quota`, `rpm quota`, `tokens per minute`,
  `requests per minute`, `per_minute` or camel-case `PerMinute`, `no spare capacity`,
  `RetryableQuotaError`) now retries and still records `failure_class: quota_exhausted`;
  a message that also names a daily (including `PerDay`), monthly, billing, or credit
  limit stays permanent.
  The retry waits at least 60 seconds on an agent step, takes at most three retries
  (`MAX_QUOTA_RETRIES_DEFAULT`) inside the declared `max_retries`, because each one is a
  full paid agent session, and keeps the policy backoff on a mapped code step, whose
  items run in sequence.
  Scalar agent steps now report every classified failure to the run pool, as mapped
  agent steps already did, including a named reset time that pauses submissions, and a
  scalar retry wait now shows in pool status as a pending retry.
  A per-minute quota refusal halves the pool’s provider ceiling at once, while hard caps
  and unrelated `quota` text such as `Disk quota exceeded` leave it alone.
  Failures from processes the pool admitted before that cut only hold recovery, a
  failure from a process admitted after it cuts again, and recovery resumes at the
  ordinary provider ramp after `quota_backoff_hold_s` (300 seconds) without another
  refusal. The pool stamps each process’s admission itself (`ProcessResult.admitted_at`)
  so a slow launch or a late report cannot turn one episode into a second cut.
  In manual mode a refusal leaves the operator’s ceiling alone.
  A resume during a hold keeps the cut ceiling even when the saved state carries an
  operator cap (`ControllerStatus.quota_hold_remaining_s`). Each response is a
  `quota_backoff` event in the pool event log, formatted by `metaproc pool events`. The
  retry stays inside the step’s declared attempt budget, so the spend-cap worst case and
  a declared `max_retries: 0` are unchanged, and the retried attempt writes its own log,
  which the spend ledger counts once.

- **Clearing an operator cap restores capacity on the next pool tick.** After
  `metaproc pool override --clear`, capacity stayed at the old cap until some later
  ceiling change, because the adaptive tick applied the operator target only while an
  override was set. It now brings capacity to the effective target whenever they differ.

- **A failing pool event log no longer replaces an item’s outcome.** A failed write of a
  `quota_backoff` event raised out of the governor after it had lowered a ceiling and
  before the semaphore enforced it, and a failed `concurrency_adjust` write raised
  after; either failed the item that reported the refusal.
  The capacity change now comes first and the write failure is logged.
  Failed writes of `retry_scheduled` and of the quota pause events
  (`quota_pause_started`, `quota_pause_tick`, `quota_pause_resumed`) are logged the same
  way: the retry still runs and leaves no pending retry behind, and a quota pause still
  lifts, where a failed progress or resume write left every later submission waiting.

- **A resume from a fresh checkout of the same revision reuses what the run completed.**
  A plan resolves a process’s `./` and `../` references to absolute paths, and a step’s
  fingerprint hashed them, so planning the same revision from a checkout at another path
  changed the fingerprint of every composite (through `uses`) and every step that loads
  a runbook (through `prompt_paths`). A resume from that checkout re-ran all of them and
  the steps downstream of them, although nothing about the steps had changed.
  `build_plan` now records on each resolved step the checkout its process was loaded
  from (`ResolvedStep.checkout_root`, the nearest directory above the process file that
  holds `.git`), and `fingerprint_step` hashes every path inside it relative to it,
  wherever the path appears in the resolved step: `uses_path`, `prompt_paths`, `inputs`,
  `env` or `prompt_prefix`. The root itself is not hashed.
  A path outside the checkout, such as a run directory or a launch input kept beside the
  runs, is hashed as before, and so is every path of a process that is not inside a
  checkout. The bytes a step references are still hashed, so an edit in the new checkout
  still re-runs the steps it touches.
  A value that names a file inside the checkout should name it in the checkout the
  resume runs from; a path into the old checkout is outside the new one and changes the
  fingerprint of a step whose resolved fields carry it.
  Upgrading changes the fingerprint of every step whose resolved definition names a path
  inside its checkout, once: a run recorded at an earlier release re-runs those steps
  and their downstream on its first resume at this one, as it would after an edit to
  each. Resume such a run at the release it launched with to avoid that.

- **`auth-check --assert-model` checks which Gemini model answered, not which was asked
  for.** For gemini-cli the assertion read the `init` event, which the CLI emits from
  its configured model before any request leaves the process, so a call the CLI rewrote
  to another model still reported a match — the routing change the flag exists to
  detect. The assertion now reads the terminal result event’s `stats.models`, counts only
  the models whose entry billed tokens, and lists each with its token count; a probe
  whose terminal event reports no model that billed fails instead of passing.
  A run refuses a Gemini result by the same rule.
  `stats.models` also lists a request that failed, with zero tokens, so until now a
  silent fallback from the requested model passed both the probe and a run’s check; both
  now refuse a result in which the requested model billed no tokens.
  `auth-check --live --variant <profile>` now probes with the profile’s own adapter
  config, `native_settings` included, as a run does; before, a profile that turned off
  `experimental.dynamicModelConfiguration` passed the probe and then had every Gemini
  result refused. The other adapters’ assertion is unchanged: Claude Code’s reads
  `system.init.model`, the model Claude Code resolved the request to; Pi’s reads
  `message.model` on the first assistant `message_start`; Codex’s reads the `model`
  field of its config preamble and fails when the preamble is absent.

- **A resume re-runs a consumer whose collected input changed.** A step that declares a
  `collect:` input was reused on resume whenever its fingerprint matched, so after a
  resume finished mapped items that had failed, the consumer and everything downstream
  kept output computed over the partial outcomes, and the run reported success.
  Metaproc now records, for each fan-in document it hands a step, a digest of what the
  document says happened (the upstream step, the totals, and each item’s key, state, and
  success) in `.state/tasks/<step>/collected-inputs.yaml`. A later run against the same
  `RUN_ID` compares that digest with the document rebuilt from per-item state.
  When it differs, the step and its descendants are invalidated like a fingerprint
  change, with a `collected input ... changed since the step last ran — invalidated:`
  line, so backfilling failed items no longer needs `--only <step> --force`. The fan-in
  document keeps each item’s full error, including its attempt log path, and consumer
  reuse follows the outcome digest, so an item that fails again with a different message
  or a new log path does not re-run its consumer.
  An unchanged resume reuses everything, and a step recorded before this change is not
  invalidated; a record that is present but does not read or validate counts as
  unreadable and therefore changed, and the resume names it.
  When the consumer is a composite, every task in its own child scopes re-runs, whether
  or not it reads the document.
  Downstream steps are re-entered rather than re-done: a downstream composite is
  invalidated at the parent level and reuses its completed child steps, exactly as after
  a fingerprint change, and a downstream mapped non-composite step (`mode: code`,
  `agent`, or `manual`) keeps its completed items’ records, since there the per-item
  record is the work itself.
  Either way the step does work only for the items its new roster adds, and an item that
  keeps its key while the content behind it changes is reused until
  `--from <step> --force` re-does it.
  A run started before this release has no record, so backfilling its failed items and
  resuming still reuses the consumer; run `--from <consumer> --force` once on such a
  run, which re-runs the consumer and its downstream and writes the record.
  `--only <consumer> --force` is not enough: it records a fresh digest without
  re-running the downstream, so the next resume reuses output computed over the old
  consumer output. An invalidated task also stays invalidated across an interrupted run:
  reconciliation no longer projects the invalidated attempt back into `status.yaml`.
  `metaproc status --steps` names a changed collected input among the causes of an
  `invalidated` step, and reports a step that has re-run since it was invalidated by its
  new completion instead of by the leftover `.stale` file.

- **A list cost that leaves out unpriced tokens says so.** An invocation whose model has
  no entry in the pricing table added its tokens to every total but nothing to
  `list_cost_usd`, so the total read as complete.
  `resources.json` and `resource-usage-summary.md` carry `unpriced_models`, naming each
  such model with its invocation count; the summary body reports the list cost as a
  lower bound, and `metaproc resource-report` lists the models.

- **Agent leaves take a host slot when their pool admits them, not before.** A
  `run-process` agent leaf under the run-owned pool acquires its host slot inside that
  pool, after pool admission, with a limit defaulting to the pool’s ceiling instead of
  4\. A slot is therefore held only while a process runs: leaves queued behind adaptive
  capacity or a `max_concurrency_hint` below `--max-concurrency` no longer wait 60
  seconds for a slot and launch without one, and each lease records the agent process it
  admitted. An explicit `resources.host_max_concurrency` still replaces the default, and
  `METAPROC_HOST_MAX_LOCAL_AGENTS` still lowers the result; a leaf without a run-owned
  pool keeps the default of 4. Terminal host-admission refusals record `waited_s`, and
  `metaproc pool events --type host_admission_denied --summary` counts waits, bypassed
  launches, and terminal wait seconds.

- **A composite step’s `execution_profile:` applies to its whole subtree.** The child
  process was planned with the launch `--variant` whatever profile the composite step
  pinned. A pinned composite now plans its child, every nested scope below it, and their
  unpinned agent leaves on its own profile, and its scope answers
  `{{run.execution_profile}}` with it.
  Agent-step pins inside the subtree still win, and every profile shares the root run’s
  RunPool.

- **`--step-variant` refuses a step it cannot override, and a resume keeps it.**
  Overrides apply to the launched process’s top-level steps that are not composite; a
  step id inside a composite child process, or a composite step itself, was silently
  ignored (or replaced the composite’s pin) and now fails launch validation with the
  steps that can be overridden.
  `run-config.yaml` records the overrides: a resume without `--step-variant` reuses
  them, a resume that passes a different set runs with it and records the change like
  any other launch-config change, and `metaproc status --steps` plans them.
  A run launched by 0.4.1, which applied overrides without recording them, has no
  recorded set, so a resume of one records the `--step-variant` set it passes.

- **Prelaunch and process-output refusals retain their causes.** Credential and input
  refusals now reach durable step status without creating an attempt; manual timeout
  closes the running task.
  A mapped code item refused for a missing input records that failure on its own status
  while its siblings continue.
  Composite failures preserve child errors and structured output paths/messages through
  fan-in. Root and child process status records output-contract failure even when all of
  the scope’s steps completed.

- **Claude honors an explicit working directory.** `working_directory` survives adapter
  validation under Claude execution profiles and sets the launched subprocess directory,
  matching Gemini and Codex.
  Omission retains the existing inherited directory.

- **Failure causes survive task, step, and run aggregation.** Mapped summaries count
  distinct recorded causes against the current item roster, ignoring each attempt’s
  evidence path, and list at most five causes within a bounded length; scalar and
  composite summaries retain their durable causes.
  Run status and process completion events preserve every failed step, and fan-in
  outcomes retain output paths and validator messages.
  Host-admission events distinguish waiting, failure, and best-effort bypass using the
  gate’s actual decisions.

- **Scalar agent timeouts follow the configured retry policy.** A subprocess timeout
  uses the same classification, backoff, credential checks, and retry limit as a
  retryable nonzero exit.
  Attempt history retains the timeout cause when the retry succeeds or the budget is
  exhausted. A timed-out process cannot be accepted as a successful shutdown, even if it
  wrote its outputs first.

- **SoftSchema CLI validation preserves each library validation record.** Structural and
  semantic results retain their skip reasons and any execution evidence the installed
  SoftSchema version reports.
  The CLI does not infer execution from the declared schema status.

- **Token counts now state their basis and evidence limits.** `output_tokens` targets
  output-rate tokens including reasoning.
  Claude and Codex report that count directly; Gemini reconstructs it from valid total
  and input counts. A partial Gemini record falls back to reported output, a lower bound
  with unknown reasoning, so cross-adapter completeness is not guaranteed.
  The normalized total sums all four available buckets: uncached input, output, cache
  reads, and cache writes.
  CLI-reported costs and calculations from pricing tables remain list-cost estimates,
  separate from provider-authoritative billing.
  `UsageStats` and `metaproc-design.md` §15.1 and §15.3 document this contract.

- **A partial Gemini stats block no longer reports its input as output.** Missing, null,
  or invalid input counts cannot justify subtracting zero from `total_tokens`. Such a
  block now retains the reported 9,429 output tokens in the regression fixture, instead
  of attributing the entire 1,650,379-token total to output-rate estimates.
  Non-finite counts are handled as unavailable, and an explicitly measured zero remains
  valid. Complete records retain the reasoning-inclusive residual.

  No artifact shape changes and no contract is widened.
  Reported figures move only for a Gemini stats block that was already being read wrong.

- **A run serves several execution profiles from its one pool.** Steps pinned to
  different profiles no longer fail when the second profile reaches the run-owned
  RunPool. A profile joins as another lane when the pool ceiling it resolves to
  (`--max-concurrency` lowered by its `max_concurrency_hint`), its host-slot limit, its
  `estimated_process_rss_bytes`, and its `initial_memory_budget_fraction` equal those of
  the profile that sized the pool, so a hint at or above the run’s ceiling matches an
  unset one, and `pool status` lists every lane.
  A profile whose values differ still fails before launch, now with an error naming each
  differing value for both profiles, because the pool keeps no per-lane resource
  accounting. `RunPool.register_lane` adds a lane to status before its first launch.
  The same rule now applies to mapped agent steps, which join the run’s pool too.

### Documentation

- `metaproc help concepts` restates §6.2 principle 7: a rerun against the same `RUN_ID`
  is simple, resumable, transparent, idempotent, and flexible; reuse follows content,
  and a resume refuses only to protect durable state, live work, or an
  `on_change: new_run` binding.
  `metaproc help developer` carries the same rule for extensions and states the launch
  contract every adapter’s foreground command shares.
- `metaproc help operator` gains the nested-scope selectors, **Spend Cap and Breaker
  Stops**, and the launch-config changes a resume records;
  `metaproc help execution-contracts` gains **Inputs: Identity, Reuse, and Evidence**;
  `metaproc help arch-file-io` gains **Write Contracts**, and `metaproc help artifacts`
  names each artifact’s contract and lists the credential files Metaproc writes.
- `metaproc help cloud-dispatch` states the image interpreter boundary the 3.14 floor
  creates and how to cross it.
- The Agent Skill’s topic catalog is regenerated for the grown documents; its guidance
  is unchanged.

## [0.4.1][] - 2026-09-10

### Fixed

- **An explicit model selection is preserved, or refused — never quietly replaced.**
  Every adapter previously validated the configured model against its own allowlist and,
  on a miss, logged a warning and passed its default instead, so a step pinned to one
  model ran on another and the run’s cost and quality were attributed to a name that
  never served it. `claude-code-cli`, `codex-cli`, `gemini-cli`, and `pi-cli` now route
  selection through one reviewed catalog: an omitted selection takes the adapter
  default, and an explicit one is either passed through exactly as written or rejected
  with an error naming the adapter and the identifier.
  `metaproc auth check` reports such a rejection as a failed check line rather than
  aborting the probe.

- **RunPool controller, health, and quota evidence survives the typed reader.** The pool
  event log already recorded the concurrency controller’s memory, provider, and operator
  ceilings, its effective target and bottleneck, active RSS and log-byte totals,
  periodic `health_sample` records, and the `quota_pause_started` / `quota_pause_tick` /
  `quota_pause_resumed` sequence, but the typed event models narrowed the extra fields
  away on read and had no model at all for the health and quota-pause records.
  A consumer reading the typed stream saw a thinner run than the one on disk and could
  not distinguish a pool waiting on a provider quota from one that had gone quiet.
  The models now retain every field the logger emits.

- **Cleanup and admission accounting survive a bookkeeping failure.** An exception while
  recording a started child no longer skips the cleanup obligations a poll failure
  already honored, so admission stays held until the child is reaped rather than being
  released under a running process.
  A failure writing `host_slot_acquired` releases the lease the caller never received
  instead of leaking a slot.
  A shutdown that fails while the pool is unwinding a caller’s exception now raises the
  original error with the shutdown failure attached as a note rather than replacing it.
  Quota-pause timers are cancelled and drained during shutdown, and the event and health
  loggers are closed even when the shutdown record fails to write.

### Added

- **A reviewed model catalog with dated evidence.** `metaproc.config.model_catalog`
  centralizes accepted identifiers, per-adapter defaults, the source URLs each entry was
  reviewed against, a review date and interval, and lifecycle notes recording retirement
  dates and account-dependent routes.
  No adapter default changed and nothing was removed from any accepted set.
  `claude-code-cli` gains `claude-fable-5-1`, `claude-fable-5`, `claude-opus-5`,
  `claude-sonnet-5`, `claude-opus-4-8`, and the `fable` alias; `codex-cli` gains
  `gpt-6-astra`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-5.6`, and
  `gpt-5.3-codex-spark`; `gemini-cli` gains `gemini-3.5-flash-lite`; and `pi-cli` gains
  the new Anthropic and OpenAI identifiers plus Gemini 3.8, 3.7, 3.6 Flash and 3.5
  Flash-Lite. `claude-fable-5-1` is accepted by `claude-code-cli` only.
  Acceptance means Metaproc preserves an identifier, not that an account, client, or API
  can serve it.

- **Pi model acceptance derives from the packaged provider catalog.** Accepted `pi-cli`
  identifiers now come from `pi-models.default.json` plus a small retained set of native
  selections, so adding a provider entry no longer requires a second, separately
  maintained allowlist edit that could silently disagree with it.
  Vertex MaaS entries resolve under both publisher-qualified and short IDs.

- **Four more Codex reasoning-effort values.** `none`, `xhigh`, `max`, and `ultra` are
  the remaining named values in the pinned codex-cli 0.147.0 parser and join `minimal`,
  `low`, `medium`, and `high`. Accepting the syntax does not mean every model supports
  every effort.

- **Pressure checks carry their hold hysteresis.** Every `pressure_check` record now
  includes `consecutive_normal` and `consecutive_elevated`.

- **Refreshed provider data.** `pi-models.default.json` adds the Gemini Vertex 3.8, 3.7,
  3.6 Flash and 3.5 Flash-Lite entries and the GPT-6 Astra and GPT-5.6 Sol, Terra, and
  Luna entries, the latter using the per-model `openai-responses` override the pinned Pi
  client supports. Vertex Gemini entries accepting image input are marked as such, and
  the `gemini-3.1-pro-preview` context window is corrected to 1,048,576 tokens.
  Entries whose exact identity this review could not establish in primary documentation
  say so. `pricing.md` is refreshed against the same sources.

### Changed

- **An unknown model name now fails the step instead of running the default.** A process
  spec, execution profile, or adapter map naming an identifier Metaproc does not
  recognize raises `unknown <adapter> model <name>` at command construction.
  Such a run was already not doing what its spec said; the failure is the disclosure.
  Check pinned model names against the accepted sets before upgrading, and extend
  `metaproc.config.model_catalog` for an identifier it does not yet carry.
  An empty-string model is treated as an explicit selection and rejected on the same
  grounds; omit the field to take the default.

- **The Agent Skill’s debugging guidance is reversed where it was wrong.** The skill
  previously told an agent never to inspect a run with ad hoc shell commands over the
  run directory, `.state/`, or `.logs/`. That holds for run state and lifecycle and not
  for debugging, since some captures merge stdout and stderr or filter native events, so
  a rollup or extracted trace can omit evidence only the captured log holds.
  The skill keeps the strong rule for state and lifecycle while directing an agent to
  read the relevant attempt’s captured output and native transcript directly when
  diagnosing a failure, report the cause with its evidence location, and say what is
  missing when the logs do not contain it.
  The committed `.agents/` and `.claude/` copies are regenerated.

### Documentation

- `metaproc help operator` gains **Direct Agent Debugging**, **Two Concurrent Runs on
  One Host** (a shared disk-backed slot gate, each run bringing its own limit, admission
  failing open, and `METAPROC_HOST_MAX_LOCAL_AGENTS` composing by minimum so it can only
  lower a cap), **Reading Pool Health**, **The Subprocess Count Is a Display Estimate**,
  and **A Green Run Is Not a Reviewed Run**.
- `metaproc help design` gains §13 “Cause Preservation at Aggregation Boundaries”: no
  aggregation boundary may discard a cause it received.
  Three current gaps are named so they are not rediscovered as novel.
  §11 now documents the fan-in manifest’s actual emitted field set, which omits the
  artifact path and rendered message a consumer may have assumed were present.
- The runpool and execution documents are aligned with the admission, pressure, retry,
  artifact, and cause-preservation contracts as they behave, and the scalar-admission
  description now matches where that gate sits for mapped as well as scalar leaves.
- The shipped-document freshness gate compares Git author timestamps in UTC, so a commit
  authored west of UTC late in the day no longer fails a document whose header is
  correct. The UTC header convention is written down alongside the check.

## [0.4.0][] - 2026-09-09

### Documentation

- The core documentation set now ships inside the package.
  `metaproc help` serves 17 topics instead of 3, covering the design doc, the
  conventions, the artifact catalog, the general framework model, the credential and
  cloud-dispatch runbooks, and all seven architecture documents, so a consumer reading
  from an installed wheel has the same documentation as a reader of the repository.
  `metaproc help` with no topic lists them in reading order with approximate sizes.
- `metaproc help developer` and the Agent Skill catalog list the full topic set.
  Regenerate committed skill copies with `metaproc skill metaproc --install`.
- Documentation paths moved: `docs/arch/` is gone, its contents now in
  `src/metaproc/docs/`; `arch-metaproc-core.md` is `metaproc-design.md`;
  `docs/releases/` is `docs/project/releases/`. Project-internal material (revision
  histories, future-work backlogs) moved under `docs/project/design/`.
- New `devtools/check_shipped_links.py` gate: a relative link in a shipped document must
  resolve inside `src/metaproc/`, so links that are valid in a checkout but dead in the
  wheel fail CI.
- New `devtools/check_doc_dates.py` gate: a shipped document’s `last updated` date must
  not be older than its most recent substantive commit.
  Reflows are ignored, so `make format` does not invalidate every date at once.

These documentation changes altered no runtime behavior, artifact shape, or CLI flag.

### Added

- **Mapped composite scopes**: a `mode: composite` step may now declare `for_each` and
  run one child process scope per item in-process under `<run>/<step>/<item-key>/`. All
  scopes share the parent run execution context and executable-leaf ceiling; each parent
  item records durable status, attempt history, validated outputs, and a result.
  Each scope binds one canonical identity to its run directory, template variables, task
  state, and child event stream, so a fixed child output path remains isolated per item.
  Dot-only item keys are rejected before path construction.
  Scope evaluation defaults to a bounded concurrency of 32 and waits for siblings to
  finish after an ordinary item exception.
  Cancellation terminally records the affected parent attempt, and mapped items emit
  start, completion, and failure events.
  The first implementation is single-host: `gcp-worker` partitioning and whole-scope
  `for_each.retry` are rejected, while retries remain available on child leaves.
  Unsupported mapped-worker topology is rejected before any DAG step or cloud dispatch
  starts.

- **Gemini 3.7 and 3.8 Flash**: `gemini-3.7-flash` and `gemini-3.8-flash` join the
  validated model set, and a `gemini-flash-38` execution profile ships beside the
  existing 3.6 one. The 3.6 profile still pins `gemini-3.6-flash`, so a profile name that
  says 36 keeps meaning 3.6, though its lane sizing moved with the other gemini-cli
  profiles. All three models sit in Google’s short-term-availability class, which retires
  a model 45 days after its replacement ships; 3.8 is the newest and therefore the
  longest-lived of the three.

### Fixed

- **A bare resume no longer re-invokes completed code fan-out items**: a `mode: code`
  step with `for_each` that is not part of an item-aligned chain received every
  non-terminal item from discovery, completed ones included, and invoked all of them.
  Resuming such a step with the same `RUN_ID` therefore re-ran every handler that had
  already succeeded and recorded a fresh attempt for each, and an item already running
  under a live sibling could be invoked concurrently.
  The step now reuses an item whose task record is `completed` or `cached` and whose
  declared output still validates, which is the same guard the aligned-chain executor
  already applied per item; both paths now share one implementation.
  Reuse is earned by a valid artifact rather than by a status file alone, so an item
  whose output has since been removed still reruns, and `--force` is unaffected.
  The step’s progress line now reports reused items instead of counting them as
  actionable.

- **A Gemini step is answered by the model it asked for**: gemini-cli rewrites any model
  id ending in `flash` that it does not recognize to its own default before the request
  leaves the process, and under Vertex authentication that default is
  `gemini-3.5-flash`. A step pinned to `gemini-3.6-flash` was answered by 3.5 with no
  error and no warning, and the CLI’s own `stats.models` named the substitute.
  Two changes close it.
  The adapter now asserts gemini-cli’s dynamic model-resolution setting beneath its
  native-settings defaults, which passes an unrecognized id through untouched, so the
  requested model reaches the provider.
  And a successful agent result whose terminal `stats.models` omits the requested model
  is now rejected for both scalar and fan-out agent steps, before valid-output rescue,
  so a substitution that happens anyway fails loudly instead of being recorded as a
  success by the wrong model.
  This is upstream `google-gemini/gemini-cli#28859`, unfixed at 0.55.1 and later, so
  upgrading the CLI is not a way out.

- **`metaproc browse` renders Metaproc kinds under browser SDK 0.5**: the Markdown and
  agent-log Metabrowser kinds are now loaded explicitly before Metaproc registers views
  that embed their renderers.
  SDK 0.5 stopped eagerly loading renderer namespaces for unrelated kinds, so a view
  that borrows one had to ask for it.

- **A refused launch reports every class of problem at once**: `run-process`,
  `run-step`, `plan`, and `deps` now collect unresolved template placeholders, unset
  operator parameters, missing input files, and unusable execution profiles together and
  report them as one grouped message, instead of raising on the first non-empty class.
  Bringing up a run took four launches to learn about four problems, and `--dry-run`
  reported the same single class.
  Process-input errors are additionally tagged as a parameter or a file, because “pass a
  `--var`” and “produce a file” are different fixes.
  Per-item messages are unchanged and a launch with one class of problem reads exactly
  as it did.

- **A fail-fast stop no longer names a flag nobody passed**: a step failure reported
  `Step '<id>' failed (--no-continue-on-error set)` unconditionally, including when the
  policy came from a default.
  The message now states the policy in force rather than asserting how it was set, and
  names `continue-on-step-failure` as well when a scope is what stopped.

- **Gemini no longer scans its whole project history at startup**: Gemini CLI runs
  session-retention cleanup as an un-awaited background task during startup.
  Before it knows which sessions are expired, cleanup enumerates the project’s saved
  conversations and parses every one of them through a single unbounded `Promise.all`.
  On an accumulated project bucket that turns a roughly 0.4 GB process tree into 5 GB or
  more for the same short prompt, which is enough to destabilize a host running several
  agents at once. The adapter now ships `general.sessionRetention.enabled: false` in its
  native settings, which makes cleanup return before it enumerates anything.
  The guard is Gemini-specific: matched probes of Claude Code, Codex CLI, and Pi under
  the same conditions found no comparable startup cost, so no equivalent setting ships
  for those adapters. Gemini native settings are also merged rather than replaced, so a
  profile-supplied `native_settings` block cannot silently drop a host-safety default it
  never mentioned. Two consequences worth knowing: Gemini no longer prunes its own
  `chats/` and `tool-outputs/` directories, so bounded retention becomes an external
  operation; and `native_settings: null` no longer suppresses settings injection
  entirely, because the retention guard is re-asserted beneath the defaults.
  An operator who deliberately sets the key still wins.

- **Gemini steps can read files excluded by ignore rules**: the adapter now ships
  `context.fileFiltering.respectGitIgnore: false` in its Gemini native settings, so the
  agent’s own file tools read ignored files anywhere in the workspace rather than only
  declared runtime inputs.
  Treat the workspace, including files such as `.env`, as readable by a Gemini step, and
  keep material an agent should not read out of the process directory rather than
  relying on an ignore rule.
  gemini-cli steps only; an operator can restore the previous behavior through
  `native_settings`.

- **The Pi adapter honors `no_session_persistence` instead of ignoring it**: `pi-cli`
  received `--no-session` unconditionally, so the key was accepted by the allow-list and
  never consulted, and a spec asking for session persistence was silently overridden.
  The default is unchanged and still stateless; only an explicit `false` now keeps
  sessions, matching how the Claude adapter already treats the same key.
  No built-in Pi profile sets `false`, so no shipped profile changes behavior.

- **The Gemini adapter no longer accepts `no_session_persistence`**: the key was in the
  allow-list but was never read, so a process spec could ask for session isolation and
  silently not get it.
  Gemini CLI has no headless flag that disables session recording, so the key is now
  rejected with an explanation rather than accepted as a no-op.
  No built-in Gemini profile set it.
  The equivalent no-op in the Pi adapter is tracked separately and unchanged here.

- **An agent’s own verdict outranks its exit code**: some adapters write every declared
  output, emit a terminal success record, and then exit nonzero while shutting down.
  A scalar agent step whose agent reported success and whose declared outputs all
  validate now completes instead of failing, and the exit code is retained as an
  accepted anomaly as attempt-owned, versioned evidence rather than discarding it.
  The in-memory attempt projection exposes that evidence through `anomalies`, while the
  existing strict `metaproc:TaskAttemptRecord/0.1` payload stays readable by prior
  releases. Readers accept the short-lived pre-release inline form so those runs remain
  usable. The override is narrow by design: it never applies to a step with no declared
  outputs, to an agent that did not claim success, or to a process the supervising
  RunPool killed. Startup banners are also no longer mistaken for failure causes — a
  terminal `result` record is consulted before the last-non-JSON-line fallback, and that
  fallback now only considers lines written after the last structured record, so a
  terminal-capability notice printed at startup can no longer be reported as the reason
  a step failed.

- **Agent transcripts are free of terminal styling**: all four agent launch paths, and
  the probe paths that launch an adapter CLI and parse its output, now seed the child
  environment with `NO_COLOR`, `FORCE_COLOR=0`, `CLICOLOR`/`CLICOLOR_FORCE` off, and
  `TERM=dumb`. A step’s authored `env` block is still applied afterward, so an explicit
  override remains possible.
  ANSI sequences in a JSONL transcript have no reader and were corrupting failure
  classification and tool-use probes.

- **A raw path an upstream step writes is execution state, not authored input**:
  `produced_refs` now covers a raw `prompt_paths` or `uses` entry whose exact path a
  step this one depends on declares as an output, so its bytes leave the step
  fingerprint the way a dep-ref’s already did and the plan can be published before the
  run produces the file.
  The match is keyed through `normalize_path_key`, so a doubled slash or a `./` segment
  no longer decides the question.
  Only transitive dependency ancestors count: a step that declares the same output path
  while running independently or downstream supplies nothing to the reader, and a path
  two upstream steps both declare is refused at plan time rather than resolved
  arbitrarily.

- **Fan-out status totals come from the recorded plan**: `run-process` fan-outs have no
  `progress.md`, which belongs to the legacy `run-parallel` surface, so `status` treated
  the number of tasks observed so far as the total and reported `pending` as zero while
  dispatch was still in progress.
  It now reads the per-step item roster from the recorded run plan when no legacy items
  file exists.

- **The Gemini adapter honors a configured working directory**: `working_directory` is
  now an accepted config key and is returned to the launcher instead of `None`, so a
  Gemini step runs where its process configuration says it should.

- **GCP runs require explicit storage posture**: `metaproc gcp run` now rejects its
  default Filestore placement when `METAPROC_GCP_FILESTORE_SERVER` is unset, before
  uploading artifacts or dispatching a job.
  Callers that intentionally want ephemeral task storage must pass `--no-filestore`.

- **GCP dispatch artifacts are immutable**: `metaproc gcp run` validates its artifact
  identity before packaging and creates wheel and workspace objects only when their GCS
  names are unused, so a later dispatch cannot replace bytes referenced by an existing
  job. Re-running a dispatch that failed after uploading stays possible: an existing
  object with an identical digest is accepted as already uploaded, while one with
  different content fails with the object name and the instruction to pick a new
  `--job-name`.

- **Gemini prompt transport ignores workspace ignore rules**: the Gemini CLI adapter
  keeps its durable audit prompt while streaming those bytes through stdin, so an
  ignored prompt path cannot block or distort prompt delivery.

- **Static validation resolves defaulted process inputs**: handler and header checks now
  resolve declared process-input defaults instead of reporting false missing-input
  failures.

- **Visualization projections preserve authored and resolved fields**: `VizModel` now
  includes public process outputs, complete process-input and default declarations, and
  the resource, failure, execution-profile, namespace, and fan-out fields carried by a
  resolved plan. The Metabrowser process and step panels render these fields, and
  projection tests enforce field parity with the authored and resolved source models.
  When a run directory is supplied, the same model includes a rebuildable view of
  scalar, mapped, and nested task records.
  A result is consumable only when it names the latest successful attempt, matches the
  current step fingerprint and declared output port, and resolves to an available
  artifact of the declared kind.
  Historical unbound, stale, missing, undeclared, and external outputs remain visible as
  diagnostics. Hydrated runs safely rebase portable paths to the local run root; no
  additional runtime ledger is written.

- **GCP credentials hydrate inside the container**: Batch job specifications now carry
  Secret Manager references rather than plaintext-expanded `secret_variables`, require
  an explicit runtime service account, reject registered credentials passed through
  `--env` or plugin bootstrap variables, and retry transient startup failures.
  Roll out the hydration-capable agent image before its dispatcher; a stale image cannot
  interpret the reference-only contract.

- **GCP artifact upload honors the selected project**: `gcp run` now passes its required
  `METAPROC_GCP_PROJECT` through wheel and workspace uploads, so service-account ADC
  without an embedded project ID can dispatch normally.

- **Fan-in failure propagation across dependency diamonds**: `require: finished` now
  tolerates failure only for affected direct dependencies collected with that policy.
  A separate success-requiring path from the same failure still blocks the consumer,
  while an unaffected required dependency does not erase the tolerant collection.

- **Resume rejects changed resolved inputs**: an existing run now compares the persisted
  resolved-variable mapping with the new launch before reusing task state.
  Only known equivalent Filestore aliases for `RUNS_DIR` normalize across local and
  cloud topology; mismatch errors list field names without exposing their values.

- **Duplicate fan-out keys fail before execution**: item discovery now rejects two
  source rows that resolve to the same `for_each.key` before either can write the shared
  task, log, output, or child-scope namespace.

- **Cloud authentication policy propagation**: `run-process --cloud` now carries the
  complete authentication-pool configuration as one typed value through orchestrator
  dispatch. Selection policy and future fields can no longer be silently dropped while
  neighboring authentication flags continue to reach the cloud job.

- **Filesystem status fails closed**: `status` and `pool status` reject a nonexistent
  local run directory instead of projecting an empty tree as complete or healthy.

- **Live ownership outranks carried terminal status**: a resumed run writes a fresh
  process projection when recursive evaluation begins, and `status`, `wait`, and
  completion checks no longer report a prior failure or cancellation as terminal while
  an orchestrator still owns the run.

- **Cloud identity and orchestrator admission remain explicit**: a mounted Filestore
  preserves attached-identity ADC precedence on persistent GCP hosts, and full-cloud
  dispatch now supplies its own `METAPROC_GCP_ORCHESTRATOR` admission marker instead of
  depending only on `BATCH_TASK_INDEX`.

- **Attempt finalization survives auth-pool teardown failure**: a credential teardown
  exception records the affected attempt as lost before propagating the operational
  error.

- **Terminal paths retain owned capacity until cleanup finishes**: local scalar agent
  launches now reuse the local launch backend and drain late launches before returning.
  On completion, timeout, or cancellation, agent and code-command process groups are
  terminated, stubborn descendants are killed, and log filters are flushed before run
  slots or host admission are released.
  Late credential leases are likewise torn down before credential capacity is released.
  The local backend now treats an explicit `PreparedLaunch.env` as the complete child
  environment, so credential variables scrubbed by an adapter cannot leak back in from
  the Metaproc process.
  Cleanup after an exited leader is fenced by process identity, cleanup failures are
  reported without replacing the command result or cancelling the remaining shutdown
  work. Ctrl-C follows cooperative asyncio cancellation; SIGTERM retains the hard
  descendant reaper for externally terminated orchestrators.
  Forced RunPool shutdown gives cancelled futures a terminal attempt and credential
  outcome, suppresses retry churn, and drains queued and late-launching submissions so
  work cannot start after the pool has closed.
  That drain is bounded; final status, events, health state, and log closure still run
  if backend cleanup wedges.
  Descendant tracking is pruned to live identities, late group members are discovered
  after leader exit, and sampled commands fence both leader and group identity before
  signalling. Active or failed work outranks carried cancellation when deriving process
  status, so a later partial run does not remain falsely cancelled.
  Long-running Python handlers can observe that request through
  `StepContext.cancel_requested()`.

### Changed

- **A scope answers to the same failure policy as the root**: `_orchestrate` walks
  topological levels, and on a step failure inside a scope it raised immediately instead
  of continuing the walk, so independent branches in that scope were never considered.
  In a mapped per-item scope, where each item is its own subgraph, one step failing
  discarded a sibling branch’s output for that item even though the sibling declared no
  dependency on it; the sibling was left `pending`, having never reached the blocked
  filter. A scope now continues past a failure exactly as the root does, blocking the
  failure’s true transitive dependents and leaving the rest to run, and still reports
  failed at the end. `--continue-on-step-failure` stays additive, so
  `--no-continue-on-error` still fails the root fast while scopes keep walking; only the
  default pair changes behavior.
  Two consequences: a failing scope now spends more, not less, because the independent
  branches it used to abandon will run; and steps that previously stayed `pending` after
  a sibling’s failure are now `completed` or `blocked`.

- **A refused launch and a failed run have different exit codes**: `run-process` and
  `run-step` now exit 2 when a launch is refused before any step runs: unresolved
  placeholders or failed process-input validation.
  This matches the documented validation exit code that `plan` and `deps` already used
  for the same two checks.
  A completed run still exits 0 and a step failure still exits 1. A retry script that
  treated any nonzero exit as a run failure will now see 2 for an invocation that never
  started.

- **Gemini lanes are sized from measured memory**: the shipped Gemini execution profiles
  estimate 250 MB per process with a 0.5 initial memory budget fraction, replacing the
  500 MB and 0.25 clean-state figures.
  With session retention off, a Gemini process measures 113 MB mean across a run tree
  and 187 MB on its own; the old estimate held a batch at 7 of 20 lanes.
  Claude profiles are unchanged.

- **Agent CLI adapter module names**: the four source modules now follow one
  executable-based convention: `claude_cli.py`, `codex_cli.py`, `gemini_cli.py`, and
  `pi_cli.py`. Adapter type strings and adapter class names are unchanged.

- **Agent CLI runtime pins**: the exact adapter contracts now target Claude Code
  2.1.234, Codex 0.147.0, and Pi 0.84.2. Each was the newest stable release outside the
  14-day package cool-off at the time of review.
  Pi’s installation hint now uses the active `@earendil-works/pi-coding-agent` package
  scope.

- **Gemini CLI runtime pin**: the local adapter, agent image, and supply-chain policy
  now agree on Gemini CLI 0.55.1, the newest stable release outside the repository’s
  14-day package cool-off at the time of review.

- **Metabrowser 0.9 and browser plugin SDK 0.5**: the optional `browser` extra now
  requires `metabrowser==0.9.1`, and the bundled Metabrowser plugin targets browser SDK
  0.5 instead of 0.1. Plugin discovery refuses a manifest declaring the wrong SDK, so
  the two move together.
  Three contract changes were carried: navigation goes through
  `mb.navigation.open({ path })` rather than the removed `mb.openPath`; the Document
  view reuses the markdown built-in’s `mountRendered`, which is what `renderRendered`
  became; and plugin assets are no longer eager tags in the page — Metabrowser loads
  them per selected kind from a declared descriptor, preserving manifest script order.
  Metaproc’s views, kinds, data hooks, and sidekick routes are unchanged, and the
  `MetaprocDomainViews.openPath` re-export, which nothing consumed, is gone.

- **Composite output boundaries are enforced**: scalar and mapped composites now
  validate every declared child-process output before completing.
  Resume revalidates those child outputs even when the mapped parent publishes only a
  subset; a missing or invalid child output makes only that item actionable again.
  Existing composite specs with inaccurate output declarations must correct or remove
  those declarations.

- **SoftSchema 0.8 structural diagnostics**: require `softschema>=0.8.0,<0.9` and map
  structural failures to its stable error `code` instead of a JSON Schema engine
  keyword. Property-level failures now resolve to the affected field in Metaproc’s
  existing `location` value.
  SoftSchema 0.8 adds a `repair` subcommand and its supporting API upstream, and always
  reports a `repairs` list on a validate result; ordinary schema verdicts are unchanged.
  `metaproc softschema repair` is unaffected and keeps routing through Metaproc’s own
  YAML repair. Supported composed and conditional schemas can therefore use
  `status: enforced` without adding a Metaproc-specific schema layer.

- **Typed cloud authentication transport**: the internal `OrchestratorDispatchConfig`
  constructor now accepts one `AuthPoolFlags` value instead of separate
  authentication-policy fields.
  This keeps the operator-to-orchestrator and orchestrator-to-worker boundaries on the
  same transport shape.

- **One credential-pool lifecycle for scalar and fan-out agents**: non-fan-out agent
  steps now lease the configured pool label, apply the same credential scope and scrub
  rules, classify failures, walk fallback labels on retry, and emit the same
  `auth_lease_acquired` and `auth_outcome` evidence as RunPool items.
  Nested leaves bind slots and event join keys to their path-relative child scope, so
  credential material stays inside the logical run tree even when a run directory is
  symlinked to another volume.
  Composite fan-out slot paths and authentication-event `run_id` values now include that
  child scope; consumers should treat the field as a run-tree path scope rather than a
  root-only identifier.
  Blocking credential storage work runs through the run-owned executor.
  Scalar quota scans run only for the blocking `refuse` posture; admission failures
  before the first launch create no attempt, while exhaustion after a retry makes the
  existing task state terminal.
  Adapter mismatches emit an explicit warning, log record, and `auth_skipped` event
  before using ambient authentication, including on worker entrypoints.

- **One execution context across recursive scopes**: local `run-process` execution now
  shares one executable-leaf ceiling across fan-out pools, scalar steps, code work, and
  composite descendants.
  Synchronous handlers and code commands use the run-owned executor, while scalar agent
  processes reuse the local launch backend without blocking the event loop.
  `--force` reaches composite descendants while root step selectors remain root-scoped.
  Command-backed code steps at the same DAG level may now run concurrently and acquire
  the shared run ceiling; fan-out paths retain their step ceilings as well.
  The executor defaults to 32 workers and grows to an explicit higher run ceiling, so
  its implementation capacity never silently reduces that ceiling.
  In the initial single-profile topology, the context also lazily owns one adaptive
  RunPool. Scalar agent leaves in every mapped child submit prepared launches to that
  pool, which supplies shared pressure response, process-tree supervision, status, and
  events. The existing run leaf ceiling and host admission remain the hard run and
  cross-run boundaries; command-backed code work retains its existing supervised path.
  Commands share the process directory, so authored steps that mutate shared files,
  repositories, or lockfiles must declare per-item paths or provide their own
  synchronization.

- **Full-cloud GCP topology is now enforced**: launching `run-process` with
  `--backend gcp-worker` from an operator host now fails unless `--cloud` is also set,
  and direct non-dry `run-parallel --backend gcp-worker` execution requires the GCP
  Batch runtime marker.
  The bare backend form remains available to the inner GCP Batch orchestrator, and dry
  runs remain available for inspection.

### Removed

- **Persistent GCP gateway compatibility**: removed `gcp remote`, `gcp remote-run`,
  `gcp self-install`, remote status routing, workstation Filestore path aliases, and the
  `METAPROC_GATEWAY_HOST` and `METAPROC_GCP_FILESTORE_REMOTE_RUNS_DIR` environment
  variables. Batch-native status and logs remain available, and filesystem-oriented
  commands now require an explicit locally visible run directory.
- **Framework-owned run archiving**: removed `gcp archive`; consumers own durable run
  publication and retention.
- **Split-tree cloud compatibility**: removed `status --cloud-runs-dir`,
  `validate --cloud-runs-dir`, and `pool retry-missing`. Hydrated and full-cloud runs
  use one run tree for state, output validation, and recovery.

## [0.3.0][] - 2026-08-25

### Added

- **Durable per-attempt task history**: scalar and fan-out work managed by
  `run-process`, `run-parallel`, or waited `run-step` now writes a typed
  `metaproc:TaskAttemptRecord/0.1` before execution and finalizes it once with its
  disposition and failure class.
  Replay consumes the exact history when present and retains status-based compatibility
  for historical run trees.
  Attempt success waits for every attempt-owned validator, including the fan-out
  write-boundary check, and outputless tasks reach a durable terminal state.
  Process startup reconciles both attempt history and mutable task status: it closes
  attempts orphaned by a crash and rebuilds a missing terminal projection without
  disturbing work owned by a live step-scoped pool.
  Resume rejects status or attempt history addressed to another run, step, or item.

- **Item-aligned chains, fan-in collections, and declared retry**: process specs can now
  chain steps against the same fan-out item, collect fan-out results into a typed fan-in
  outcome, and declare retry policy in the spec.
  A resume enters a chain even when its head is already complete, rerunning the
  incomplete tasks and reusing the completed ones; `--force` remains the explicit
  operation for invalidating a step and its downstream work.

- **Actionable invalid-output retries**: agent steps append the latest structured
  validation failures to the next retry prompt, including output, failure kind, path,
  contract, invariant, location, and message.
  Fan-out and non-fan-out execution use the same feedback; transport failures never
  create or replace it.

- **Schema conform for agent-authored YAML**: a frontmatter scalar that YAML would
  resolve to the wrong type is requoted against the contract that is about to judge it,
  so a value genuinely named `1850` survives a `type: string` field.
  The contract’s own model decides what is wrong — only pydantic `string_type` errors
  are acted on — and the document’s own serializer decides how to rewrite it, so `1.10`,
  `007`, `1e3`, and `0x1F` keep their written form.
  A real type disagreement still fails.

- **Structured contract failure primitives**: validation failures now carry softschema’s
  `validator`, `path`, and `message` rather than a rendered sentence, plus a `kind` that
  subdivides `INVALID_OUTPUT` and adds `unreadable`. `validate_item_outputs_detailed`
  exposes them; `validate_item_outputs` keeps its existing string view.

- **Host admission for scalar launches, and RunPool as a library**: a `run-process`
  invocation with no `for_each` is now admitted through the same host gate as fan-out
  work, so several orchestrators on one machine account for each other instead of
  launching blind. Admission is deliberately best-effort: an unreachable gate or a wait
  timeout lets the launch proceed rather than failing a step that worked before
  admission existed. Enabled for the local backend.

- **GCP Batch dispatch hardening**: `metaproc gcp run` accepts repeatable
  `--workspace-package PATH` to install current-branch consumer packages, prints Batch
  state transitions while provisioning and executing, and emits an exact resource
  identity that `gcp status`, `gcp logs`, and `gcp cancel` can reattach to.
  Default workspace archives exclude top-level and vendored Metaproc source layouts, and
  safe in-repository symlinks are materialized as regular archive content while external
  links and directory-link cycles are rejected.

### Changed

- **Code-step outputs are no longer YAML-repaired**: `run-parallel`’s `mode: code`
  fan-out ran the frontmatter auto-repair pass over each item’s declared outputs before
  validating them, which `run-process`’s code path never did.
  Both code paths now leave the document alone, so a handler that emits unparsable
  frontmatter fails its item instead of being silently rewritten.
  Repair and conform stay scoped to agent-authored output.
  A process whose code handler was relying on the repair pass will start reporting
  `invalid_outputs`; fix the handler’s serializer rather than the artifact.

- **A Gemini CLI below the supported minimum is refused up front**: the adapter passes
  `--skip-trust`, which gemini-cli introduced in 0.40, so an older CLI failed every
  agent step partway through a run with an unexplained “Unknown arguments”.
  This was previously only a warning.
  The refusal reports the version found, the path it resolved, and the remedy; drift at
  or above the minimum stays a warning.
  A stale CLI shadowing the pinned binary on `PATH` now fails immediately instead of
  costing a whole run.

- **`cryptography` moves to 50.0.0**, retiring the audited advisory waiver for
  `GHSA-g6cj-pr64-35w5` / `CVE-2026-69247`. No advisory waiver is active in this
  release.

- **Development toolchain**: this repository now pins uv 0.12.3 and Node 24.19.0, tracks
  the `simple-modern-uv` v0.5.0 template, and installs its pinned, checksum-verified
  toolchain at agent session start.
  This affects contributors, not consumers of the published package.

### Fixed

- **Retry classification no longer depends on an artifact’s filename**: the decision to
  retry a missing output or give up on a structural mismatch was recovered by
  substring-matching a rendered error sentence that contained the artifact’s name.
  Two declared outputs missing for the same transient reason could receive opposite
  verdicts because one was named for a schema manifest.
  The decision now reads the structured failure kind.

- **Representation-only validation failures**: `date`, `datetime`, `time`, `Decimal`,
  and `UUID` values are normalized to their serialized form before the structural pass,
  so a quoted and an unquoted YAML date stop disagreeing.
  Only types with an unambiguous serialized form convert.

- **Cloud log tailing**: Cloud Logging entry datetimes are normalized to RFC3339 before
  being used as tail watermarks, fixing a log tail that could fail mid-run.
  A blocking generic run now reuses and closes one Cloud Logging client instead of
  leaking a client per poll.

- **Wheel overrides preserve the image dependency closure**: a verified Metaproc wheel
  override installs with `--no-deps`, keeping the audited dependencies and per-package
  release-cutoff exceptions baked into the image, and nested `uv` commands stay on the
  baked environment after package installation.

## [0.2.1][] - 2026-08-09

### Added

- **Self-identifying typed IDs**: `metaproc.ids` now provides registered
  `prefix-payload` allocation, validation, deterministic derivation, timestamped child
  derivation, and read compatibility for published underscore-form identities.
- **Exact GCP run correlation**: orchestrator and worker jobs retain a readable run
  label and a collision-resistant exact-identity key.
  Cloud inventory recovers the exact run ID from structured job metadata and keeps
  colliding readable labels separate.
- **Ledger-backed resource observability**: normalized runtime and agent evidence now
  drives strict hierarchical reports, provider meters, coverage gaps, reporting-only
  budgets, terminal finalization, inactive-run recovery, and CLI and Metabrowser views.
- **Code-step telemetry**: handlers and child processes launched by `run-process`,
  `run-step`, and `run-parallel` contribute CPU, memory, and lifecycle evidence to the
  root run ledger.
- **Installed version option**: `metaproc --version` reports the distribution version.

### Changed

- **Default run IDs**: generated run IDs are compact, time-ordered `run-...` typed
  identities. Process and title remain metadata instead of identity components;
  `RUN_ID_TEMPLATE` remains available for explicitly configured legacy formats.
- **Cloud run lookup**: `gcp status`, `gcp logs`, and `gcp cancel` query the exact
  identity key and recover mixed-generation, unkeyed jobs only when their structured
  `RUN_ID` verifies as the same run.
  Fully legacy runs retain the readable-label fallback.
  Local-directory status reads the immutable identity from run config rather than a
  process-directory basename or sanitized job label.
  Exact typed run IDs are not constrained by the legacy 63-character label heuristic.
- **Resource document contract**: new `resources.json` files use the registered
  `metaproc:ResourcesDocument/0.1` token.
  Strict readers for historical `metaproc.resources/v1` and `metaproc.resources/v2`
  artifacts remain available.
- **SoftSchema dependency**: Metaproc now requires `softschema>=0.6.0,<0.7` and follows
  its document terminology.
  Consumer repositories control their own dependency-source resolution.
- **Portable Agent Skill and documentation map**: generated agent-specific skill copies
  are drift-checked against the packaged skill, and the public docs route users through
  audience-oriented manuals and maintained architecture references.

### Fixed

- **Resource finalization and attribution**: inactive successful runs no longer recover
  as failed, historical refreshes write the complete report set, code-mode sampling
  excludes unrelated processes, and nested or fan-out work retains its owning node and
  item identity.
- **Tool latency**: paired Claude and Gemini tool spans derive a non-negative duration
  from valid timestamps instead of rolling up as zero.
- **Cloud source preflight**: vendored and submodule Metaproc paths are detected before
  dispatch so current-branch source changes cannot silently use image-baked code.
- **Cloud artifact contracts**: environment templates and operator docs include the
  required SHA-256 value for each downloaded wheel and workspace URI.

## [0.2.0][] - 2026-07-31

### Added

- Dependency-aware execution of Markdown process specs.
- Local, agent-CLI, and optional GCP Batch execution backends.
- Resumable run state, validation, tracing, resource reports, and RunPool controls.
- Credential-pool operations and adapter integrations.
- A packaged Metabrowser plugin and portable Agent Skill.
- Reproducible uv-based development, verification, build, and publishing workflows.

### Changed

- Require `softschema>=0.4.0,<0.5` and `frontmatter-format>=0.4.0,<0.5` (previously
  `softschema>=0.1.4,<0.2` and `frontmatter-format>=0.3.0`). See the
  [softschema 0.2.0](https://github.com/jlevy/softschema/releases/tag/v0.2.0) and
  [softschema 0.3.0](https://github.com/jlevy/softschema/releases/tag/v0.3.0),
  [softschema 0.4.0](https://github.com/jlevy/softschema/releases/tag/v0.4.0), and
  [frontmatter-format 0.4.0](https://github.com/jlevy/frontmatter-format/releases/tag/v0.4.0)
  release notes for the complete upstream migration surface.
- `metaproc softschema validate` now includes softschema’s `outcome` discriminator
  (`valid`, `invalid`, or `input_error`) alongside the existing `ok` field.
- Mapping-based YAML and frontmatter writes are deterministic and alias-free: repeated
  lists and mappings are expanded instead of emitting anchors.
  Cyclic values raise `YamlSerializationError` without replacing an existing target.

### Breaking

- `metaproc softschema compile` now requires `--contract CONTRACT_ID`. softschema 0.3
  makes the contract id a required input to `compile_model`, so the sidecar always
  records the contract it was compiled for.
- Softschema 0.2 enforces the contract-id grammar `[namespace:]Name[/version]`. This
  applies to plugin `Contract` registrations, process-spec `schema` fields, artifact
  `softschema.contract` metadata, and the `--schema` and `--contract` CLI options.
  All externally authored IDs must use the new form.
  Metaproc’s structure-report ID is now `metaproc:StructureReport/v1`, renamed from
  `metaproc.structure_report.v1`; the other built-in IDs were already valid.
- Structure reports written by earlier versions no longer validate.
  Regenerate them with `metaproc structure-report`, or update both `softschema.contract`
  and `structure_report.schema` to `metaproc:StructureReport/v1`.
- Softschema 0.3 and 0.4 restrict YAML inputs to bounded, JSON-compatible values.
  Aliases and anchors, merge keys, explicit tags, duplicate or non-string keys, unsafe
  integers, negative zero, non-finite numbers, excessive depth, and oversized inputs are
  rejected. Bare and quoted date- or timestamp-shaped scalars are accepted as strings in
  0.4; callers that need temporal objects must construct them explicitly after
  validation.
- Compiled schemas are validated offline and remote `$ref` targets are never fetched
  implicitly. Schemas consumed through Metaproc must be self-contained: use local `$defs`
  references or a registered Pydantic model instead of network-resolved references.

[unreleased]: https://github.com/jlevy/metaproc/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/jlevy/metaproc/releases/tag/v0.7.0
[0.6.1]: https://github.com/jlevy/metaproc/releases/tag/v0.6.1
[0.6.0]: https://github.com/jlevy/metaproc/releases/tag/v0.6.0
[0.5.0]: https://github.com/jlevy/metaproc/releases/tag/v0.5.0
[0.4.1]: https://github.com/jlevy/metaproc/releases/tag/v0.4.1
[0.4.0]: https://github.com/jlevy/metaproc/releases/tag/v0.4.0
[0.3.0]: https://github.com/jlevy/metaproc/releases/tag/v0.3.0
[0.2.1]: https://github.com/jlevy/metaproc/releases/tag/v0.2.1
[0.2.0]: https://github.com/jlevy/metaproc/releases/tag/v0.2.0

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
