---
title: "Architecture: File I/O Utilities"
description: The curated metaproc.io public surface for atomic writes, compression-transparent reads, frontmatter helpers, templates, and artifact paths.
author: metaproc team
status: Approved
---
# Architecture: File I/O Utilities (`metaproc.io`)

**Date:** 2026-07-26 (last updated 2026-12-30) **Status:** Approved

`metaproc.io` is the curated public import surface for downstream callers and shared
internal use. Every helper documented here is importable directly from `metaproc.io`:

```python
from metaproc.io import (
    iter_jsonl_objects, read_yaml_file, to_yaml_string, atomic_output_file,
)
```

The surface re-exports helpers from `frontmatter_format` and `strif` without changing
their behavior. Metaproc’s compression-aware artifact readers and strict template
renderer are local implementations.

## Public Surface

| Helper | Source | Purpose |
| --- | --- | --- |
| `iter_jsonl_objects` | `metaproc.io.artifact_io` | Stream a JSONL file (plain or compressed) as dicts |
| `iter_jsonl_records` | `metaproc.io.artifact_io` | Stream a JSONL file as `(line_no, dict)` |
| `iter_text_lines` | `metaproc.io.artifact_io` | Stream a text file (plain or compressed) line by line |
| `iter_artifact_paths` | `metaproc.io.artifact_io` | Iterate matching logical streams, one file each |
| `ArtifactPath` | `metaproc.io.artifact_io` | A stored file and the logical artifact it holds |
| `resolve_existing_artifact` | `metaproc.io.artifact_io` | Find the on-disk path for a logical artifact |
| `artifact_exists` | `metaproc.io.artifact_io` | Check whether a logical artifact has any backing file |
| `logical_path` | `metaproc.io.artifact_io` | Strip a compression suffix from a path |
| `artifact_sidecar_path` | `metaproc.io.artifact_io` | A sidecar path next to the logical artifact name |
| `ArtifactDecodeError` | `metaproc.io.compression` | `OSError` raised when a compressed artifact cannot be decoded |
| `read_yaml_file` | `frontmatter_format` | Read a plain YAML file |
| `write_yaml_file` | `frontmatter_format` | Write a plain YAML file (atomic) |
| `from_yaml_string` | `frontmatter_format` | Parse a YAML string |
| `to_yaml_string` | `frontmatter_format` | Serialize to a YAML string |
| `new_yaml` | `frontmatter_format` | Custom ruamel YAML handle (advanced) |
| `new_dump_yaml` | `metaproc.io.yaml_dump` | `new_yaml` handle for dumping that keeps the pure-Python emitter |
| `fmf_read` | `frontmatter_format` | Read frontmatter MD (body and metadata) |
| `fmf_read_frontmatter` | `frontmatter_format` | Read frontmatter MD (metadata only) |
| `fmf_split_frontmatter` | `frontmatter_format` | Split raw frontmatter and body offsets from a string |
| `fmf_write` | `frontmatter_format` | Write frontmatter MD (atomic) |
| `FmFormatError` | `frontmatter_format` | Exception raised by frontmatter parse failures |
| `YamlSerializationError` | `frontmatter_format` | Exception raised for cyclic mapping-based writes |
| `fmf_read_artifact` | `metaproc.io.frontmatter` | Compression-aware `fmf_read` |
| `fmf_read_frontmatter_artifact` | `metaproc.io.frontmatter` | Compression-aware `fmf_read_frontmatter` |
| `read_yaml_artifact` | `metaproc.io.frontmatter` | Compression-aware `read_yaml_file` |
| `atomic_output_file` | `strif` | Stage a file and publish it in one step (context manager) |
| `atomic_write_text` | `strif` | Publish a whole string atomically (UTF-8) |
| `atomic_write_bytes` | `strif` | Publish a whole byte buffer atomically |
| `copyfile_atomic` | `strif` | Copy a file and publish it in one step |
| `copytree_atomic` | `strif` | Copy a directory tree and publish it in one step |
| `temp_output_file` | `strif` | Private staging file with no published destination |
| `temp_output_dir` | `strif` | Private staging directory with no published destination |
| `write_secret_text` | `metaproc.io.secret_io` | Publish a file that is never readable beyond its owner |
| `SECRET_FILE_MODE` | `metaproc.io.secret_io` | The mode `write_secret_text` publishes at (`0o600`) |
| `render_template` | `metaproc.io.templating` | Render strict `{{name}}` placeholders from an explicit mapping |
| `strip_template_frontmatter` | `metaproc.io.templating` | Remove the template contract from a rendered document |
| `TemplateRenderError` | `metaproc.io.templating` | Error raised for missing or unused strict template values |

Typed envelope helpers (`load_frontmatter_typed`, `load_yaml_typed`) and state-file
helpers in `metaproc.io.state_io`, `metaproc.io.dispatch_manifest`,
`metaproc.io.claimed_items`, `metaproc.io.orchestrator_lease`, `metaproc.io.overrides`
stay on their submodules.
Callers that need those specialized contracts import them directly from their owning
module.

## Use This, Not That

| Operation | Use |
| --- | --- |
| Read YAML file from path | `metaproc.io.read_yaml_file(path)` |
| Read YAML from string | `metaproc.io.from_yaml_string(s)` |
| Serialize to string | `metaproc.io.to_yaml_string(value)` |
| Write YAML file (atomic) | `metaproc.io.write_yaml_file(value, path)` |
| Dump through a configured handle (e.g. keep explicit nulls) | `metaproc.io.new_dump_yaml(...).dump(value, stream)` |
| Read state-artifact YAML (plain or compressed) | `metaproc.io.read_yaml_artifact(path)` |
| Read frontmatter MD (plain or compressed) | `metaproc.io.fmf_read_artifact(path)` |
| Read frontmatter MD metadata only (plain or compressed) | `metaproc.io.fmf_read_frontmatter_artifact(path)` |
| Write frontmatter MD (atomic) | `metaproc.io.fmf_write(path, body, metadata)` |
| Write a JSON or text file | `metaproc.io.atomic_write_text(path, text, make_parents=True)` |
| Write a file from a producer that needs a pathname | `metaproc.io.atomic_output_file(path, make_parents=True)` |
| Write a credential or any owner-only file | `metaproc.io.write_secret_text(path, text)` |
| Copy a file or tree into a published location | `metaproc.io.copyfile_atomic` / `copytree_atomic` |
| Private scratch file with no published destination | `metaproc.io.temp_output_file()` |
| Create-only claim (lock, lease) | `xflock.xflock` / `xflock.acquire_xflock` |
| Iterate JSONL records as dicts (plain or compressed) | `metaproc.io.iter_jsonl_objects(path)` |
| Iterate JSONL with line numbers (plain or compressed) | `metaproc.io.iter_jsonl_records(path)` |
| Render a strict document template | `metaproc.io.render_template(text, values)` |
| Append-only JSONL event log | `path.open("a")` and `json.dumps(...) + "\n"` |

Downstream packages should use `metaproc.io` for the helpers in this table.
These re-exports form the documented compatibility surface.
Metaproc implementation modules may import `frontmatter_format`, `strif`, or a
specialized `metaproc.io` submodule directly when they need an internal symbol, avoid a
circular import, or keep an implementation dependency explicit.
Those internal import paths are not downstream compatibility guarantees.

## Write Contracts

Every write to a path has exactly one contract, and the code should make it obvious
which. `tbd guidelines filesystem-rules` owns the definitions; this table says which
helper expresses each one here.

| Contract | What a reader may observe | Helper |
| --- | --- | --- |
| **Publish, replacement allowed** | No file, the old contents, or the complete new contents | `atomic_write_text`, `atomic_write_bytes`, `atomic_output_file`, `write_yaml_file`, `fmf_write`, `write_secret_text` |
| **Publish, replacement forbidden** | An existing destination is preserved; otherwise the complete new file appears in one step | Stage the file, then use a no-replace commit primitive; no general helper is exported here |
| **Exclusive name creation** | One creator reserves the name; file contents may still be incomplete | `xflock` for directory locks, `path.open("x")` for files |
| **Append** | Records accumulate; concurrent writers do not race on the file position | `path.open("a")` |
| **Live stream** | Output as the producer writes it, incomplete by design | `path.open("w")` handed to a subprocess or a tailing reader |
| **Private staging** | Nothing—the file has no published destination | `temp_output_file`, `temp_output_dir` |

Only the first two require atomic publication, and in practice that means every write
that completes a file before a reader should see it: durable state, a report, an export,
a cache entry, a prompt snapshot.
Business importance is not the test.

Exclusive creation is a separate contract: `open("x")` prevents overwriting an existing
file, but exposes the new name before its contents are written.
It is suitable for claims whose readers already handle incomplete initialization, not
for publishing a completed document atomically.

Routing an append or a live stream through replacement **weakens** it.
An append forced through replace-the-whole-file has to read and rewrite the file, which
loses the concurrency property that made append correct and turns an O(1) write into an
O(size) one. A live log published atomically does not exist until the producer exits,
which is the opposite of what `metaproc tail` and a subprocess transcript are for.

`devtools/check_atomic_writes.py` enforces this and runs in `make lint`. It flags a
truncating write (`write_text`, `write_bytes`, `open(..., "w")`) whose destination is
not a staged temp path, and it recognizes staging through `atomic_output_file`,
`temp_output_file`, `temp_output_dir` and `TemporaryDirectory`, including paths derived
from them.
This is a syntactic guard, not complete Python data-flow analysis; unsupported
staging patterns need an explicit contract.
Appends and `open("x")` are not flagged.

Where a non-atomic write is correct, name the contract at the site rather than working
around the check:

```python
log_fh = log_path.open("w")  # write-contract: live-stream -- the operator tails this
```

The contract must be one of `live-stream`, `private-staging`, `create-only`, or
`external-tool`, and must carry a reason after `--`. A bare suppression is rejected:
naming a contract records a decision, and that is the point of the escape hatch.

Two things atomic publication here does **not** promise:

- **Crash durability.** An atomic rename gives atomic visibility, not survival of power
  loss. Only an explicit `fsync` gives that, and Strif does not do one.
  `commands/gzip_text.py` does, and is the in-repo reference for a write that needs it.
- **Mode preservation.** A staged file starts with the temp file’s mode, not the
  destination’s, so replacing a file does not carry its permissions over.
  Where the mode matters, set it on the staged path before the context exits—or use
  `write_secret_text`, which creates the staged file at `0o600` before the first byte
  lands rather than narrowing it afterwards.

Do not pass `backup_suffix` for anything a reader polls.
Strif moves the old destination to the backup before installing the new one, so the
destination is briefly absent, and `status.yaml`, `process-status.yaml`,
`runpool-status.yaml`, the orchestrator lease and the kill sentinel are all polled.

## Directory Locks

Shared-filesystem mutual exclusion uses [`xflock`](https://github.com/jlevy/xflock)
(`xflock.xflock` for scoped critical sections, `xflock.acquire_xflock` for leases held
across calls, `xflock.inspect_xflock` for read-only inspection, `xflock.clean_xflock`
for offline container cleanup, and `xflock.is_valid_lock_name` for validating lock
filenames; lock errors inherit from `xflock.XfLockError`, including
`InvalidLockContainerError` and `LockCancelledError`). Do not use `flock(2)`, `fcntl`,
`filelock`, or `portalocker`: kernel-held advisory locks do not fail closed or remain
inspectable across NFS, Filestore, and SMB.

Each lock is a persistent, self-contained directory `<path>/` (`f02` format) marked by
an immutable zero-byte `<path>/.xflock-f02` file, holding active owner metadata at
`<path>/held/owner-<token>.json` with transient staging and retirement state inside
`<path>/` and no sibling `.locktmp/` directories.
Because idle `<path>/` containers remain on disk after release, check lock state with
`inspect_xflock(path)` rather than `path.exists()`, and remove idle containers offline
with `clean_xflock` or `xflock clean`. Pass `private=True` for owner-only credential and
settings locks (`0o700`/`0o600` on POSIX) and `cancel_event` when an async caller needs
cooperative cancellation while contending for a lock.
`xflock` reclaims locks automatically only when the recorded owner is on the same host,
boot, and PID namespace and its process is proven dead; remote locks or directories with
unrecognized entries stay held rather than being evicted by age, and legacy `f01` or
non-lock directories fail fast with `InvalidLockContainerError`. Upgrading from Metaproc
v0.8.0 (`xflock` 0.2.x `f01`) is non-rolling because `f01` and `f02` callers cannot
share a lock path concurrently: stop active runs and remove any leftover legacy `f01`
lock directories (from crashed v0.8.0 runs) and `*.locktmp/` directories before
upgrading, and run `xflock clean` before rolling back.
When a lock is left behind by a dead remote host, inspect and release it with the
`xflock` CLI procedure in
[Clearing Stuck Locks](metaproc-operator-reference.md#clearing-stuck-locks).
For full protocol and CLI details, see the
[xflock reference](https://github.com/jlevy/xflock/blob/v0.3.0/docs/xflock-reference.md)
and [xflock CLI guide](https://github.com/jlevy/xflock/blob/v0.3.0/docs/xflock-cli.md).

## Compressed Artifacts

A logical artifact such as `attempt.jsonl` may be stored as `attempt.jsonl`,
`attempt.jsonl.gz`, or `attempt.jsonl.zst`. The codecs are a closed set of two, gzip and
Zstandard, defined in `metaproc.io.compression`; each `Codec` owns its suffix, reader,
writer, the decoded size its container records, its HTTP `Content-Encoding` token, and
the backend exceptions it translates.
`codec_for_path` is the only suffix test, and `ArtifactPath.codec` is the only place a
reader consults it.

`ArtifactPath` separates two sizes, and neither depends on the codec:

- `disk_size` is the bytes the file occupies as stored.
- `logical_size` is the bytes of the decoded stream.
  It is read from the container when the container records it (always, for artifacts
  Metaproc writes) and counted by decoding otherwise.
  It serves display, thresholds, and cache keys; a reader tracking an offset into a
  decoded stream must not compare against it, because a container’s figure can describe
  one member or frame of several.

A compressed artifact that cannot be decoded raises `ArtifactDecodeError`, an `OSError`,
from the stream that reads it, so an `except OSError` around any artifact read already
covers a truncated, corrupt, or mislabelled file, whichever codec wrote it.

When one logical stream exists in more than one encoding, the plain file is preferred,
then `.gz`, then `.zst`; `iter_artifact_paths`, `resolve_existing_artifact`, and
`artifact_exists` all apply that order, and a `.partial` staging file is never an
artifact. Metaproc’s own writers (`metaproc gzip-text` and the post-step log pass)
produce `DEFAULT_WRITE_CODEC`, gzip today, with `--codec zstd` available; every
registered codec is always readable, so mixed-codec run directories are ordinary.

## YAML Parser Boundaries

Most modules parse YAML and frontmatter through `metaproc.io`. Modules may import
`ruamel.yaml.YAMLError` directly to catch the dependency’s specific parse failures.
Two engine paths select their parser or serializer behavior explicitly:

- **`metaproc/engine/yaml_repair.py`** splits frontmatter manually before calling
  `frontmatter_format.from_yaml_string` for guarded validity checks, both before and
  after heuristic repair.
  Documents the supported reader already accepts keep their original bytes and values; a
  native-parser rejection alone does not trigger repair.
  For malformed input, only the parser-identified failing scalar is quoted, preserving
  valid siblings and their YAML context.
  Repair stops after eight corrections; unsupported or still-invalid input is left
  unchanged, with no partial write.
- **`metaproc/engine/schema_conform.py`** builds its serializer through the curated
  `new_yaml`, but in **round-trip** mode (`typ="rt"`) rather than the default `safe`,
  and reconfigures it: `allow_aliases=True` so an author’s anchor is not expanded into a
  duplicated mapping, `suppress_vals` disabled so an explicit null is never dropped, an
  explicit `null` representer so a null’s spelling does not depend on emit order, and
  `preserve_quotes` plus the artifact templates’ indentation so a one-scalar fix is a
  one-line diff. It imports `ruamel.yaml.YAML` for the return annotation only.

Tests may use `yaml.safe_dump` to construct synthetic fixtures.
That use does not define the production serialization contract.

## `frontmatter_format` Gotchas

The wrapper module `metaproc/io/frontmatter.py` carries one-line `# NOTE:` markers for
these. The longer version:

1. **Reads use `typ="safe"`.** YAML comments are dropped on parse, so a read-then-write
   round trip silently strips comments.
   This matches stdlib `yaml.safe_load` behavior.
2. **`to_yaml_string` suppresses `None` and empty-dict values by default.** PyYAML’s
   `safe_dump` does not.
   If you need a `None` value to round-trip (e.g., as an explicit `key: null` in the
   output), use `new_dump_yaml(suppress_vals=lambda _v: False)` to get a handle that
   does not suppress, then call its `.dump` method.
3. **Only `---`, `----`, `<!---`, `#---`, `//---`, `/*---` are valid frontmatter
   delimiters.** Five-dash openers (`-----`) are rejected by the parser.
4. **Hash-style frontmatter (`#---`) allows `#`-prefixed lines (shebang, PEP 723
   metadata) before the delimiter.** Other styles do not; any non-delimiter content
   before the opener is an error.
5. **Mapping-based writes are alias-free by default.** Repeated acyclic lists and
   mappings are expanded, so equal values serialize identically regardless of Python
   object identity. Cycles raise `YamlSerializationError` before an atomic target is
   replaced. Low-level YAML helpers expose `allow_aliases=True` when aliases are
   deliberate; `fmf_write` callers can supply raw YAML frontmatter for that advanced
   case.
6. **YAML dumping handles keep pure-Python emitters.** The supported frontmatter-format
   `new_yaml()` factory uses pure parsing and emitting even with `_ruamel_yaml`
   installed. Metaproc’s `new_dump_yaml` takes the same arguments and keeps the pure
   emitter if a customizer changes it, so output stays deterministic and complete at the
   end of each dump. `to_yaml_string`, `write_yaml_file`, and `fmf_write` dump in
   round-trip mode, which always uses the pure emitter.
   `from_yaml_string`, `read_yaml_file`, and frontmatter readers use the checked C
   parser on compatible inputs, with guards and parser-error fallback to pure ruamel.
   Frontmatter-format’s public `yaml_parser_mode()` reports `c-first` or `pure`;
   `FRONTMATTER_FORMAT_PURE_YAML=1` forces pure parsing.
   Softschema exposes the same mode API for validation inputs, with
   `SOFTSCHEMA_PURE_YAML=1` as its control.

If a specific call site relies on any of these behaviors in a non-obvious way, add a
concise `# NOTE:` that explains why the behavior matters there.

## References

- `src/metaproc/io/__init__.py`
- `src/metaproc/io/frontmatter.py`
- `src/metaproc/io/artifact_io.py`
- `src/metaproc/io/compression.py`
- `src/metaproc/io/templating.py`
- [`frontmatter-format`](https://github.com/jlevy/frontmatter-format)
- [`strif`](https://github.com/jlevy/strif)
- [`xflock`](https://github.com/jlevy/xflock)

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
