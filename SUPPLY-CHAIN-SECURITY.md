# Supply-Chain Security

Dependencies and build tools are code execution boundaries.
Review this document before adding, upgrading, or invoking a package.

## Required Defaults

- Use uv for Python resolution, execution, and tools.
  Do not use raw `pip` or an activated virtual environment.
- Apply a 14-day release cool-off with `uv.toml`, `UV_EXCLUDE_NEWER`, or the equivalent
  explicit uv flag.
- Commit `uv.lock`, install it with `uv --config-file uv.toml sync --locked` so lock
  drift fails the build, and execute commands with
  `uv --config-file uv.toml run --frozen` so they cannot resolve dependencies.
- Commit `package-lock.json`, use exact JavaScript tool versions, and install it with
  `npm ci`.
- Run locked JavaScript tools with `npx --no-install`; use exact versions for one-shot
  `uvx` tools.
- Disable npm lifecycle scripts unless a reviewed package specifically requires them.
- Keep npm’s release-age gate, exact-save behavior, and lockfile generation enabled.
- Use npm 11.10 or newer so `min-release-age` is enforced rather than ignored.
- Pin GitHub Actions to reviewed full commit SHAs.
- Pin the CI and publishing Node release instead of resolving a moving major version.
- Build without isolated dependency re-resolution and test the wheel in a clean
  environment.

## Review Before Adding

Confirm:

1. the dependency is necessary and existing code cannot provide the capability;
2. the package name, publisher, source repository, and license are correct;
3. the selected release is at least 14 days old;
4. the release artifacts and install behavior are expected;
5. transitive dependency growth is proportionate;
6. the lockfile change contains no unexplained package or source changes.

## Audited First-Party Exceptions

First-party libraries track their latest release.
The 14-day cool-off exists to let a compromised third-party publish be caught by someone
else before it reaches this build; that argument does not apply to code published from a
repository maintained alongside this one, where the diff is reviewable directly.
Holding a first-party dependency back therefore buys no supply-chain safety and costs
currency, so an exception names the current release rather than whichever one happened
to be current when the exception was written.

Each exception is still audited: an entry below records the release it was reviewed
against and what changed, and a version bump requires a fresh review, not an edited
version number.

Six exact first-party releases carry explicit cool-off exemptions in this repository
(two previously exempt first-party dependencies, `softschema==0.11.0` and
`kpress==0.3.12`, have cleared the 14-day window and no longer carry `uv.toml` package
exclusions, with their reviewed digests retained below for audit traceability):

- `xflock==0.3.0`, adopted under the owner’s first-party cool-off exemption on
  2026-12-30 (upgraded from `0.2.0`). MIT license, `jlevy/xflock` source repository (tag
  `v0.3.0`, verified PGP-signed commit `05b7240c27cf1c59633afa096adb69d3d3c19232`),
  Python `>=3.11,<4.0` floor, zero runtime dependencies, zero install hooks, and a
  zero-dependency `xflock` console script (`xflock._cli:main`). Reviewed against
  `0.2.0`: moves locks to the self-contained `f02` container layout
  (`<lock>/.xflock-f02`, `<lock>/held/owner-<token>.json`, eliminating sibling
  `.locktmp/` directories), adds fail-fast `InvalidLockContainerError` for legacy `f01`
  or non-lock directories, and adds `clean_xflock` / `xflock clean`, cooperative
  `cancel_event` (`LockCancelledError`), `private=True` owner-only permissions
  (`0o700`/`0o600`), `on_foreign_entries="warn"`, `format_release_command` /
  `XfLock.release_command()`, `XfLock.assert_owned()`, context-managed `XfLock`, and
  `LockTimeoutError.holder_owner`. Published via PyPI OIDC Trusted Publishing on
  2026-12-30T06:55:15Z; the wheel
  (`894ff677455fdae8b077521244c2a9cea20da99ac756245d36bd30126bdeafe9`) and source
  distribution (`0219f4d520f800bfee8fd9d4dfa91dab4470e96cc2674aef9415556009f62cea`) are
  non-yanked and match the GitHub Release `release-manifest.json`, verified commit
  signature, and `uv.lock`, with zero transitive dependency growth;
- `frontmatter-format==0.5.1`, adopted under the owner’s first-party exemption in the
  compatibility series required by Softschema 0.9.1+. Reviewed against `0.4.0`: same MIT
  license, `jlevy/frontmatter-format` source repository, Python `>=3.10,<4.0` floor, and
  sole `ruamel-yaml>=0.18.10` dependency, now excluding `0.19.0`. The lock keeps
  `0.19.1`. The used APIs remain available.
  It adds guarded C-first readers, a pure-parser fallback and public
  `yaml_parser_mode()`, while keeping pure emitters and instance-local representers and
  constructors. The 0.5.1 patch adds unique atomic temporary writes with mode
  preservation, scalar escaping and a clib-specific native-parser gate.
  Both release wheels were non-yanked and matched their PyPI SHA-256 digests, and
  neither contains installation hooks.
  Their runtime modules match the published
  [frontmatter-format](https://github.com/jlevy/frontmatter-format/tree/a9e062a1859dc4ad2a68cc8343ca3b8a6c40ca4c/src/frontmatter_format)
  release sources;
- `metabrowser==0.19.0`, the current release, used by the development and plugin test
  group and by the optional `browser` extra.
  Published on 2026-12-28T05:13:27Z and adopted under the owner’s first-party cool-off
  exemption on 2026-12-29. Reviewed against `0.9.1`, the release it replaces here: same
  AGPL-3.0-or-later license, `jlevy/metabrowser` source repository, and Python
  `>=3.12,<4.0` floor.
  The wheel (`de91e3292fdf0a9eae666ece65a04f46300326b9860a590285f51d4114b693b1`) and
  source distribution
  (`519aa4507de9e430a416ec89a2289fe2549212d00863c5d7b85d11094aa912a8`) are non-yanked
  and match PyPI and `uv.lock`. Relocking updated only `metabrowser`
  (`0.9.1 -> 0.19.0`), `softschema` (`0.9.1 -> 0.11.0`, published 2026-11-30, outside
  the 14-day cool-off; wheel
  `860c54b6f782ff1df3d210f4dc2abfc609401773626e7bc800454866cb64cf5f`, sdist
  `5fda1342884831093cd613a894212d17e6109fd65b61589f6edd81548bf45353`), `kpress`
  (`0.3.5 -> 0.3.12`, published 2026-11-30, outside the 14-day cool-off; wheel
  `53abe2d3f5045b9f9ddfd5df13e717b7538ad49122e60ec5f55b1bdb82f60399`, sdist
  `8a180a359c78f51d2582f73f689d24eb32198c5d55c0639a39dc30f3a9dac2f2`), and added one
  transitive dependency required by Metabrowser’s PDF preview: `pypdfium2==5.15.2`
  (uploaded 2026-11-09, clearing the 14-day cool-off; publisher `pypdfium2-team`;
  `BSD-3-Clause` / `Apache-2.0` license; zero transitive dependencies; 22 prebuilt
  platform wheels bundling `libpdfium`, installed exclusively as wheels under
  `no-build = true`, with every lockfile digest matching PyPI). It advances the browser
  plugin SDK from `0.5` to `0.9`, a contract change: plugin discovery refuses manifests
  targeting another SDK and loads cross-plugin providers via declared `requires = [...]`
  and `mb.plugins.load(...)`, so this release was adopted together with the Metaproc
  plugin migration that answers it;
- `flowmark-rs==0.3.2`, used to format and verify Markdown.
  This first-party release was reviewed against `0.3.1`; its formatting output is
  unchanged, while its skill, publishing, and Markdown-parser configuration are more
  reliable;
- `get-tbd==0.8.1`, the current release of the issue-tracking and agent-integration CLI,
  adopted inside the cool-off as a first-party release.
  Reviewed against the `0.8.0` recorded here previously: same MIT license, same
  `jlevy/tbd` source repository, same twelve direct dependencies, same npm publisher
  (GitHub Actions OIDC), and the same `f08` tbd format, so it carries no data migration.
  It has no lockfile effect, since the CLI is installed globally or run through `npx`
  rather than declared in `package.json`. Adopted through the supported
  `tbd setup --auto` path, which regenerates the hooks, skill files, `AGENTS.md` block,
  and the recorded fallback version together; the generated hooks read that one
  configured fallback rather than hardcoding a version in each script.
  The 0.8.0 entry this replaces recorded the f07-to-f08 format migration and the first
  release of the `agent-session-bootstrap` guideline that generalizes this repository’s
  own toolchain bootstrap; both remain in effect;
- `simple-modern-uv==v0.5.0`, the Copier template this repository is generated from,
  applied inside the cool-off as a first-party release.
  Reviewed against the `v0.4.0` recorded previously in `.copier-answers.yml`: same MIT
  license and `jlevy/simple-modern-uv` source repository.
  It has no lockfile effect of its own—it is a template applied with `copier update`,
  not a declared dependency—and the update was run under the ordinary gate
  (`uvx --exclude-newer "14 days" copier@9.17.0`). Its rendered changes to this
  repository are reviewed in the diff rather than taken on trust: the project-owned
  `uv.toml` and `UV_CONFIG_FILE` selection, the pinned action and toolchain bumps below,
  and the dev-dependency floors it raises.

The exceptions are package-scoped in configuration and do not weaken the global gate.
Changing any version requires a new review and an updated rationale.
An entry naming a release older than the current first-party release is drift: bring the
pin forward and rewrite the rationale together, in one reviewed change.

The generated agent-integration scripts read one exact release from
`tbd_fallback_version` in `.tbd/config.yml` rather than repeating it per script.
Hooks prefer an already-installed `tbd` binary and otherwise use that exact pinned npm
release as a zero-install fallback.
The session bootstrap also installs the pinned, checksum-verified `gh` 2.92.0 binary
into a user-local bin directory when `gh` is missing.
Refresh the generated hooks, skill files, and that fallback version together with
`tbd setup --auto`.

`devtools/ensure-toolchain.sh` does the same for the Node and uv toolchain itself, so an
agent session that starts from a bare container can run the Make targets.
Claude Code and Codex both invoke that one shared script at session start.
It installs the repository’s own pins, never the newest release: it resolves Node from
`.node-version` and uv from the `uv.toml` `required-version` range, verifies each
download against a checksum pinned in the script, and refuses a mismatch.
The pinned uv may sit inside that range rather than being tied to its floor: the range
states which uv line the committed lockfile is valid for, while the pin selects the
newest release in that line that has cleared the cool-off.
A newer Node major would carry an npm outside the `engines` range, which
`engine-strict=true` turns into a failed `npm ci`. Bump a pin in its canonical file and
in that script together; `check_supply_chain.py` fails when they disagree, or when
either agent stops running the bootstrap ahead of its other session hooks.
[Agent toolchain bootstrap](docs/agent-toolchain-bootstrap.md) records this repository’s
pins, wiring, and guard; `tbd guidelines agent-session-bootstrap` states the general
pattern, including when a provisioned image is the better answer.

## Agent CLI Pins

The four agent CLIs the adapters drive are third-party npm packages that Metaproc does
not install: no `package.json` or lockfile entry names them.
Each adapter pins one exact release in a `PINNED_*_VERSION` constant, and operators and
deployment images install that release.
A pin therefore changes which binary the adapter’s version check expects, not this
repository’s dependency closure, but it is held to the same 14-day cool-off.

The 2026-12-28 refresh moved Codex to `0.177.4` (published 2026-12-12T22:05Z) and Gemini
CLI to `0.73.0` (published 2026-12-08T22:52Z), each the newest stable release outside
the 14-day cool-off window at review time (cutoff 2026-12-14); no advisory is fixed only
in a later release of either.
Codex `0.177.4` ships byte-identical `models.json` presets to `0.180.0` (including
`gpt-6.3-astra` and `gpt-6.2-*`), and Gemini CLI `0.73.0` ships byte-identical
`models.ts` routing to `0.74.1`.

### Audited Third-Party Cool-Off Exceptions

Two third-party releases are adopted inside the cool-off by the owner’s explicit,
case-by-case exemption on 2026-12-28 (replacing the lapsed 2026-11-18 exemptions for
Claude Code `2.1.325` and Pi `1.5.2`). The primary reason is model support paired with
headless and advisory fixes: Claude Opus 5.6 (`claude-opus-5-6`) and Claude Sonnet 5.6
(`claude-sonnet-5-6`, released 2026-12-21) first appear in Claude Code `2.1.354` and Pi
`1.11.0`, and Pi `1.12.0` adds `semver@7.8.6` fixing `GHSA-rfgr-cjwv-66j6`. Each
exemption lapses when its release clears the window; a later version needs a fresh
review.

- **Claude Code `2.1.358`** (`@anthropic-ai/claude-code`, published 2026-12-24T03:45Z),
  replacing `2.1.325`; it clears the 14-day window on 2027-01-07. It is chosen over the
  `2.1.354` minimum for `claude-opus-5-6` and `claude-sonnet-5-6` because `2.1.354` also
  fixes headless `claude -p` regressions (`--json-schema` reporting success after a
  content-filter stop, `--no-session-persistence` leaving background temp output on
  disk, and `mcp_tool` hooks skipped after session expiry), and `2.1.355`–`2.1.358`
  follow with reliability and auto-mode fixes.
  Reviewed against `2.1.325`:
  - Same package name and `SEE LICENSE IN README.md` license, with a byte-identical
    `LICENSE.md` file.
  - Same seven-file wrapper and install model: `postinstall`
    (`node -e "require('./install.cjs')"`) copies the platform binary from an
    exact-version optional dependency over the `bin/claude.exe` placeholder.
    `install.cjs` adds only a 15-line partial-unpack error diagnostic; it still reads
    files and, on macOS only, runs `sysctl`, and fetches nothing.
  - Zero `dependencies`, the same eight exact-pinned platform `optionalDependencies`, no
    transitive growth, and `engines.node` lowered from `>=22.0.0` to `>=18.0.0`.
  - Same publisher: GitHub Actions trusted publishing (OIDC).
  - Neither release carries an npm provenance attestation; both the wrapper and
    installed platform package pass `npm audit signatures`.
  - The installed `darwin-arm64` binary reports `2.1.358 (Claude Code)` and its SHA-256
    (`82c0947e258f28cc8531d6d37fb367f06f2731c9bc06368a54038250c34b8d89`) matches an
    independently downloaded `@anthropic-ai/claude-code-darwin-arm64@2.1.358` tarball.
- **Pi `1.12.0`** (`@earendil-works/pi-coding-agent`, published 2026-12-25T18:49Z),
  replacing `1.5.2`; it clears the 14-day window on 2027-01-08. Paired with Claude Code
  `2.1.358` because `1.11.0` adds `claude-opus-5-6`, `claude-sonnet-5-6`, and
  `gemini-helium` (alongside `gpt-6.3-astra` in `1.10.0` and the Gemini 4 / GPT-6.2
  built-ins), and `1.12.0` updates `semver` to `7.8.6` (published 2026-11-02T17:05Z,
  cleanly outside the cool-off) fixing `GHSA-rfgr-cjwv-66j6` (moderate ReDoS), building
  on `1.8.0`’s `cross-spawn@7.1.2` (`GHSA-ghv9-86vm-4v8m`) and `minimatch@11.0.13`
  (`GHSA-cf2h-pxjq-68xw`, `GHSA-hqmv-qgp3-jx75`, `GHSA-c859-jr93-m5j4`) updates.
  Reviewed against `1.5.2`:
  - Same MIT license, `earendil-works/pi` repository, and GitHub Actions OIDC trusted
    publishing.
  - SLSA v1 provenance names `build-binaries.yml@refs/tags/v1.12.0` at commit
    `145f6b3a1f9239e82e587ad60a17290227ae1b55` for
    `@earendil-works/pi-coding-agent@1.12.0` and all seven sibling exact-pinned
    `@earendil-works/*@1.12.0` packages; the attested SHA-512 matches the tarball.
  - Direct dependency diff vs `1.5.2`: exactly one added direct dependency, the
    first-party `@earendil-works/pi-schema@1.12.0` (MIT license, same repository, same
    SLSA tag and commit); no removed dependencies; four third-party minor/patch bumps
    (`semver` `7.8.5` → `7.8.6`, `undici` `8.12.3` → `8.12.4`, `minimatch` `11.0.3` →
    `11.0.13`, `cross-spawn` `7.0.6` → `7.1.2`), all published outside the 14-day
    window.
  - The Pi packages define no install scripts; `protobufjs@7.6.6` is the only package in
    the resolved tree with an install script.
  - Pi ships no `npm-shrinkwrap.json`, so third-party dependencies float and stay under
    the cool-off; only the `@earendil-works` scope is exempt.
    The adapter’s install hint keeps the gate:
    `npm install -g --ignore-scripts --min-release-age=14 '--min-release-age-exclude=@earendil-works/*' @earendil-works/pi-coding-agent@1.12.0`.
    Verified in a clean temporary directory on 2026-12-28: resolves 121 packages
    (including `semver@7.8.6`), every third-party package outside the window,
    `npm audit` reports 0 vulnerabilities, and `npm audit signatures` verifies all 121
    registry signatures and 41 attestations.
  - Behavior pinned back where Pi allows it: the adapter passes `--no-mcp`, and the
    packaged `pi-models.default.json` keeps
    `anthropic.compat.supportsMessageThreads: false` (verified valid in Pi `1.12.0`’s
    `models.schema.json`). Pi `1.7.0` removed install telemetry, so the adapter’s
    `PI_TELEMETRY=0` is now a harmless no-op kept for older installed binaries.

## Audited Advisory Waivers

An advisory is waived only when the vulnerable code path is unreachable from this
dependency closure and the fix is not yet installable under the cool-off.
Severity alone does not decide it: a high-severity finding in an API nothing here calls
carries no exposure, while any finding in a reachable path is fixed rather than waived.
Waivers are per-ID, live in the `audit` target, and are removed as soon as the fix
becomes eligible.

No waiver is active.

The previous waiver, `GHSA-g6cj-pr64-35w5` / `CVE-2026-69247` (high, CVSS 8.2) in the
`cryptography` `pkcs7` `EnvelopedData` decryption path, was removed for the 0.3.0
release: its fix, `cryptography` 50.0.0, cleared the cool-off and is now locked.

The September 2026 `urllib3` security release is locked at `2.8.0`, replacing `2.7.0`
without an advisory waiver.
It fixes `GHSA-8988-9cw3-xx77`, `GHSA-vxq7-64xx-v4gw`, and `GHSA-gh4c-6fx4-qh6g`. The
[PyPI release](https://pypi.org/project/urllib3/2.8.0/) uploaded its wheel and source
distribution on September 15, more than 14 days before adoption; both carry
trusted-publishing attestations from `urllib3/urllib3`. The
[upstream release](https://github.com/urllib3/urllib3/releases/tag/2.8.0) has a signed,
immutable tag and documents the HTTPS proxy TLS behavior correction.
The package keeps the MIT license, Python `>=3.10` floor, and dependency metadata of
`2.7.0`; the lock change replaces only its version and two artifact records, with no
transitive growth.

`certifi` is locked at `2026.10.23`, replacing `2026.10.19`, without an advisory waiver.
`2026.10.19` fixed `GHSA-6q48-6c7w-9gw2` (critical): eight eMudhra intermediate CAs that
chain to the `emSign ECC Root CA - G3` root have compromised private keys, so a holder
of one can issue a certificate for any hostname, and an on-path attacker can then read
or modify TLS traffic from any client trusting the bundle.
`2026.10.23` keeps that fix and answers no advisory of its own.

Unlike the `urllib3` adoption above, `2026.10.19` was adopted *inside* the cool-off,
through a package-scoped `exclude-newer-package` pin in `uv.toml`. Waiting was not an
alternative to review there: every `certifi` release from `2019.03.09` carries the
affected root, so no older pin avoids the advisory, and the fix is reachable rather than
unreachable, which the waiver rule above resolves in favor of fixing.
Exposure is the `gcp` extras and the dev groups, which pull `certifi` through `requests`
and through `httpcore` and `httpx` respectively; the `browser` extra does not reach it,
and Metaproc’s core dependencies do not include it.

That pin recorded its own removal condition: the first ordinary relock after 2026-11-03,
when `2026.10.19` cleared the 14-day window on its own.
This is that relock, so the entry is gone and `certifi` resolves under the global
cool-off again. An `exclude-newer-package` entry is only a ceiling, so once the release
it admitted had cleared the global window the entry admitted nothing further and instead
held the trust store at `2026.10.19`, hiding `2026.10.23`.

`2026.10.23` was audited as a trust-store change rather than a code change, on the same
terms as the release it replaces: `core.py` is byte-identical to `2026.10.19`,
`__init__.py` differs only in its version string, and the two wheels otherwise carry the
same modules, so the substance is the PEM bundle.
It removes two more emSign roots, `emSign Root CA - C1` and `emSign ECC Root CA - C3`,
taking the bundle from 120 certificates to 118 and leaving `emSign Root CA - G1` as the
only emSign root still trusted; `2026.10.19` had restored all three of those after
`2026.10.18` removed every emSign root wholesale.
The bundle diff is 51 removed lines and no added line, so this relock trusts strictly
less than the pin it replaces, and the four Mozilla CA program roots that pin accepted
early (`SECOM TLS ECC Root CA 2024`, `SECOM TLS RSA Root CA 2024`,
`Telia EC TLS Root CA v3`, and `Telia RSA TLS Root CA v3`) are unchanged here.
The [PyPI release](https://pypi.org/project/certifi/2026.10.23/) uploaded its wheel and
source distribution on 2026-10-23, more than 14 days before adoption, so the ordinary
cool-off admits it; the wheel carries a trusted-publishing attestation from
`certifi/python-certifi` built by `release.yml`, and its locked SHA-256 matches PyPI.
The package keeps the MPL-2.0 license, the Python `>=3.7` floor, and the empty
dependency metadata of `2026.10.19`, so the lock change replaces only its version and
artifact records with no transitive growth.

`opentelemetry-api` is locked at `1.45.2`, replacing `1.45.1`, without an advisory
waiver. It fixes `GHSA-mf5v-w3w3-f6cg` / `CVE-2026-126360` (moderate, CVSS 5.3):
quadratic-time `traceparent` parsing, a denial of service against any caller that parses
an attacker-supplied trace header.
Every release before `1.45.2` carries it, `1.45.1` included, so the `1.45.1` entry this
replaces was accurate when written and went stale when the advisory was published on
2026-11-13; the fix it recorded, `GHSA-xcq7-p3pf-p88h` for unbounded `tracestate`
parsing, is untouched and remains in effect.
Metaproc does not import OpenTelemetry; it arrives transitively through the Google Cloud
client libraries of the `gcp` extras.
The [PyPI release](https://pypi.org/project/opentelemetry-api/1.45.2/) uploaded its
wheel and source distribution on 2026-10-29, more than 14 days before adoption, so the
ordinary cool-off admits it with a plain relock and no package-scoped pin; PyPI reports
no provenance bundle for the wheel, as for `1.45.1`. The package keeps the Apache-2.0
license, the Python `>=3.10` floor and the `typing-extensions>=4.5.0` dependency of
`1.45.1`, so the lock change replaces only its version and artifact records, with no
transitive growth.

`pyasn1` is locked at `0.6.5`, replacing `0.6.4`, without an advisory waiver.
It fixes `GHSA-9m75-vc3g-4x39`, `GHSA-mm57-4v3p-rchx`, `GHSA-fm9c-5rcf-2q5p`, and
`GHSA-2qm8-x737-gmw5` (each high, CVSS 7.5): quadratic-time decoding of constructed
strings and indefinite-length `ANY` values, binary `REAL` values, schemaless containers,
and constructed `BIT STRING` values.
Metaproc does not import `pyasn1`; it arrives through `pyasn1-modules`, which
`google-auth` requires for the `gcp` extras.
Its only importer in this closure is the `_python_rsa` fallback in `google-auth`, which
also needs the `rsa` package; the lock does not contain `rsa`, so nothing loads the
decoder. The [PyPI release](https://pypi.org/project/pyasn1/0.6.5/) uploaded its wheel
and source distribution on 2026-10-27, more than 14 days before adoption, so the
ordinary cool-off admits it; PyPI reports no provenance bundle for either file, as for
`0.6.4`. Both artifacts were compared with the unsigned upstream tag `v0.6.5` (commit
`5d16736`): the wheel’s 32 modules and 149 of the source distribution’s 156 files are
byte-identical to the tag, and the remaining files are setuptools-generated metadata.
The package keeps the BSD-2-Clause license, the Python `>=3.8` floor and the empty
dependency metadata of `0.6.4`, so the lock change replaces only its version and
artifact records, with no transitive growth.

Re-review a waiver whenever the closure changes such that the affected code could become
reachable.

## Native YAML Emitter Test Dependency

The isolated `make test-yaml-c-emitter` lane uses `ruamel.yaml.clib==0.2.15` to test the
optional C emitter and guarded reader that the ordinary installation does not provide.
This is the native implementation used by `ruamel.yaml`; no existing pure-Python
dependency can exercise that boundary.

The [PyPI release](https://pypi.org/project/ruamel.yaml.clib/0.2.15/) is maintained by
Anthon van der Neut, points to the
[ruamel-yaml-clib source](https://sourceforge.net/p/ruamel-yaml-clib/code/ci/default/tree/),
and carries the MIT license.
Its reviewed CPython 3.14 wheels for Linux x86_64 (`manylinux_2_17`/`manylinux_2_28`)
and macOS arm64 were uploaded on 2025-11-16, outside the 14-day cool-off.
Each contains the native `_ruamel_yaml` extension and distribution metadata, with no
Python dependencies or install scripts.

[`devtools/requirements-yaml-c-emitter.txt`](devtools/requirements-yaml-c-emitter.txt)
pins the version and the two PyPI SHA-256 wheel hashes.
The lane permits binary wheels only and requires matching hashes, so it cannot fall back
to an unreviewed source build or another platform’s artifact.
It installs into a separate target directory exposed only to these YAML tests, leaving
`uv.lock`, production dependencies, and the ordinary suite unchanged.
The lane fails if the extension or C emitter is unavailable; it tests the actual status,
scale-state, scale-override, and kill-sentinel writers.
It also checks frontmatter repair with the guarded reader in C-first and forced-pure
modes, preserving valid flow collections and repairing malformed scalars.
The supported frontmatter-format and Softschema releases guard their C-first readers and
fall back to pure parsing; see
[installation](docs/installation.md#optional-yaml-c-extension).

## Verification

`devtools/check_supply_chain.py` checks only safeguards that span configuration files:
npm safety settings, exact direct npm specifications, npm registry and integrity data,
the uv cool-off, matching nvm and fnm versions, agreement between the toolchain
bootstrap’s pins and their canonical files, both agents running that bootstrap first,
each agent’s copy of a generated hook script matching its twin, full-SHA action
references, and trusted publishing isolation (read-only verification and build separated
from a checkout-free OIDC publish job).

The configuration files own dependency versions, build behavior, lint and type ratchets,
workflows, and documentation.
`make verify` installs both locks, runs the configured linters and type checkers,
executes the tests and audits, builds the package, inspects its contents, and exercises
the installed wheel, CLI, data, documentation, Agent Skill, and Metabrowser plugin
surface.

CI and publishing also run `npm audit --audit-level=moderate` after installing the exact
lock.

Treat an unexpected lockfile source, install script, binary artifact, or publish-time
change as a blocker until it is explained and reviewed.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
