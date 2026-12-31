# Metabrowser SDK 0.10 Upgrade

Metaproc 0.8.1 pairs with Metabrowser 0.19.0 and SDK 0.9. Keep this pair in the same
Python environment. A host accepts exactly one SDK version, so upgrading either the
manifest or the host alone removes the Metaproc views from discovery.

The
[SDK change](https://github.com/jlevy/metabrowser/blob/3cb11a9b3811db72034754b0df491b6a6799b1e2/changelog.d/mb-6wcx.md)
requires a typed `MetabrowserIndexProgress` descriptor for
`window.metabrowser.renderIndexProgress`. The Metaproc plugin draws its own progress
indicators and has no calls to that method.
Keep the `markdown` and `agents` requirements and the existing view registrations.

## Test an Unreleased Host

Use a disposable copy of Metaproc and a fresh uv environment.
Leave the published tool installation and the checkout’s lock intact.
Build the candidate host wheel from its pinned commit with its locked build tools.
In the disposable copy, set the `browser` extra to that wheel’s exact version and
`sdk_version = "0.10"` in both the
[plugin](../../src/metaproc/metabrowser_plugin/plugin/manifest.toml) and
[test fixture](../../tests/fixtures/sample_plugin/manifest.toml).
Install the resulting Metaproc wheel alongside the host wheel and reviewed dependencies
from the two locks.

For the checks below, run the commands in the disposable copy with
`UV_PROJECT_ENVIRONMENT` pointing to the isolated environment.
Use the same commands in a normal checkout after `make install` to check the released
pair. The `--no-sync` flag keeps uv from restoring the published pin during rehearsal.

```shell
uv --config-file uv.toml pip check --python "${UV_PROJECT_ENVIRONMENT:-.venv}"
uv --config-file uv.toml run --frozen --no-sync metab plugins show metaproc --json
uv --config-file uv.toml run --frozen --no-sync metab plugins show sample_plugin --plugins-dir tests/fixtures --json
uv --config-file uv.toml run --frozen --no-sync metab doctor --offline --json
uv --config-file uv.toml run --frozen --no-sync pytest -q -rs tests/test_metabrowser_*.py
```

Expect `entry-point:metaproc`, the matching SDK version, and no discovery errors.
The JavaScript sample loads from the extra directory.
The installed entry point supplies Metaproc’s Python data hooks.

## Check the Views

Serve a temporary copy of the [offline example](../../examples/offline-smoke/). Use the
printed directory in a second terminal for the live check.

```shell
demo=$(mktemp -d)
cp -R examples/offline-smoke/. "$demo/"
mkdir "$demo/.logs"
echo '{"event":"step_start","step_id":"extract","process":"demo"}' > "$demo/.logs/events.jsonl"
echo "$demo"
```

The example’s `needs` entries order the steps.
To see artifacts flow between steps, edit only the copy of `offline-smoke.process.md`
under `$demo`. Under `s2`, add `inputs: { source: { ref: s1.out } }` alongside `needs`.
Under `s3`, add `inputs: { source: { ref: s2.out } }`. Under `process`, alongside
`steps`, add `outputs: { result: { ref: s3.out, as: path } }`. Previewing the file
requires no process execution.

```shell
uv --config-file uv.toml run --frozen --no-sync metab serve "$demo" --offline --no-open
```

1. Open `offline-smoke.process.md` at the printed server URL. In **Visual**, verify the
   three steps `s1`, `s2`, and `s3` form a chain.
2. Select **Data Flow**. Check that `s2` consumes `s1.out`, `s3` consumes `s2.out`, and
   the process publishes `s3.out`.
3. Open `.logs/events.jsonl` in **Log** and verify the `extract` event.
   In the second terminal, change to the printed directory and append events.

```shell
for step in prepare transform publish
do
  printf '{"event":"step_start","step_id":"%s","process":"demo"}\n' "$step" >> .logs/events.jsonl
  sleep 3
done
```

Check that the browser receives an `append` event on `/api/stream` and displays the new
step without a page reload.

## Adopt the Published Release

Once Metabrowser 0.20.0 is on PyPI, make these changes together.

1. Review the published artifacts and dependency changes against
   [supply-chain policy](../../SUPPLY-CHAIN-SECURITY.md).
   The candidate uses KPress 0.4.0, `markdown-it-py` 4.3.0, `mdit-py-plugins` 0.7.0, and
   `nh3` 0.3.8. Check the final wheel’s requirements.
   Document any first-party exceptions for Metabrowser and KPress in the policy and
   `uv.toml`. Keep the 14-day third-party cool-off.
2. Pin `metabrowser==0.20.0` in `pyproject.toml`, update both manifests to SDK 0.10, run
   `make lock`, and review and commit `uv.lock`. Refresh the SDK references in the
   README, installation guide, plugin documentation, and design manual.
   Regenerate the bundled skill with `metaproc skill metaproc --install`.
3. Run `make verify` and repeat the discovery and view checks against the published host
   and built Metaproc wheel before announcing compatibility.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
