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

## Prepare a Private Workspace

Start a fresh Bash shell in a clean Metaproc checkout.
Use Python 3.14, the [development tools](../development.md), and Node 24.19.0 from
[.node-version](../../.node-version).
Set `TMPDIR` to a trusted, writable absolute directory on local storage.
Keep this shell for all subsequent steps.
The wheel test runs an isolated uv build, so export the 14-day cool-off for child
processes too.

```shell
set -eu
umask 077
export UV_EXCLUDE_NEWER='14 days'
unset METABROWSER_PLUGINS_DIRS PYTHONPATH
[[ ${TMPDIR:?} == /* ]] || exit 1
stage=$(mktemp -d "$TMPDIR/metaproc-sdk.XXXXXXXX") || exit 1
test -d "$stage" || exit 1
export METABROWSER_CONFIG_DIR="$stage/config"
export METABROWSER_CACHE_DIR="$stage/cache"
export METABROWSER_STATE_DIR="$stage/state"
export METABROWSER_RECORD_RECENT=0
mkdir "$METABROWSER_CONFIG_DIR" "$METABROWSER_CACHE_DIR" "$METABROWSER_STATE_DIR"
```

For the released pair, run `make install` and go to
[Check Discovery and Registration](#check-discovery-and-registration).
For SDK 0.10, continue below.

## Test an Unreleased Host

Set `METABROWSER_REPO` to a local Metabrowser clone with the candidate commit and
release tags. Create two disposable Git worktrees from local clones and record both
commits. Each wheel uses its own locked build tools.
The test environment starts with Metaproc’s locked development dependencies, excluding
the editable project, the released host and the four packages replaced below.

```shell
host=3cb11a9b3811db72034754b0df491b6a6799b1e2
consumer=$(git rev-parse --verify HEAD)
printf 'Metabrowser %s\nMetaproc %s\n' "$host" "$consumer"
git clone --shared --no-checkout "${METABROWSER_REPO:?}" "${stage:?}/host"
git clone --shared --no-checkout . "$stage/consumer"
git -C "$stage/host" checkout --detach "$host"
git -C "$stage/consumer" checkout --detach "$consumer"

build_wheel() (
  cd "$stage/$1"
  export UV_PROJECT_ENVIRONMENT="$stage/$1-build"
  uv --config-file uv.toml sync --frozen --only-group build --python 3.14
  uv --config-file uv.toml build --wheel --no-build-isolation \
    --python "$UV_PROJECT_ENVIRONMENT/bin/python" --out-dir "$stage/wheels"
)
build_wheel host
cd "$stage/consumer"
export UV_PROJECT_ENVIRONMENT="$stage/test"
uv --config-file uv.toml sync --frozen --all-groups --no-install-project \
  --no-install-package metabrowser --no-install-package kpress \
  --no-install-package markdown-it-py --no-install-package mdit-py-plugins \
  --no-install-package nh3
uv --config-file uv.toml pip install --python "$UV_PROJECT_ENVIRONMENT" \
  --no-deps "$stage"/wheels/metabrowser-*.whl
```

Use the installed host version for the staged `browser` extra.
Update both the [plugin](../../src/metaproc/metabrowser_plugin/plugin/manifest.toml) and
[test fixture](../../tests/fixtures/sample_plugin/manifest.toml) to SDK 0.10. Take the
four reviewed runtime replacements and their wheel hashes from the host lock.
The host’s `uv.toml` carries its KPress exception.
Leave the original checkout and both lockfiles unchanged.

```shell
cd "${stage:?}/consumer" || exit 1
uv --config-file uv.toml run --frozen --no-sync python - "$stage" <<'PY'
import sys
import tomllib
from importlib.metadata import version
from pathlib import Path

stage = Path(sys.argv[1])
lock = tomllib.loads((stage / "host/uv.lock").read_text())
packages = {f"{p['name']}=={p['version']}": p for p in lock["package"] if "version" in p}
with (stage / "runtime.txt").open("w") as out:
    for pin in ("kpress==0.4.0", "markdown-it-py==4.3.0", "mdit-py-plugins==0.7.0", "nh3==0.3.8"):
        hashes = ("--hash=" + w["hash"] for w in packages[pin]["wheels"])
        print(pin, *hashes, file=out)

def replace_once(filename: str, old: str, new: str) -> None:
    path = Path(filename)
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f"Expected one {old} in {path}")
    path.write_text(text.replace(old, new))

replace_once("pyproject.toml", "metabrowser==0.19.0", "metabrowser==" + version("metabrowser"))
for manifest in ("src/metaproc/metabrowser_plugin/plugin", "tests/fixtures/sample_plugin"):
    replace_once(manifest + "/manifest.toml", 'sdk_version = "0.9"', 'sdk_version = "0.10"')
PY
uv --config-file "$stage/host/uv.toml" pip install --python "$UV_PROJECT_ENVIRONMENT" \
  --no-deps --require-hashes --only-binary :all: -r "$stage/runtime.txt"
build_wheel consumer
uv --config-file uv.toml pip install --python "$UV_PROJECT_ENVIRONMENT" \
  --no-deps "$stage"/wheels/metaproc-*.whl
```

## Check Discovery and Registration

Run these checks in the same shell.
Use `--no-sync` to keep the staged wheels in place and `python -m pytest` to run the
checked-out tests with that environment’s interpreter.

```shell
test "$(uv --config-file uv.toml run --frozen --no-sync node --version)" = v24.19.0
uv --config-file uv.toml pip check --python "${UV_PROJECT_ENVIRONMENT:-.venv}"
uv --config-file uv.toml run --frozen --no-sync metab plugins show metaproc --json
uv --config-file uv.toml run --frozen --no-sync metab plugins show sample_plugin --plugins-dir tests/fixtures --json
uv --config-file uv.toml run --frozen --no-sync metab doctor --offline --json
uv --config-file uv.toml run --frozen --no-sync python -m pytest -q -rs tests/test_metabrowser_*.py
```

Require zero failed or skipped browser tests.
Expect `entry-point:metaproc`, the matching SDK version, and no discovery errors.
The JavaScript sample loads from the extra directory.
The installed entry point supplies Metaproc’s Python data hooks.

## Check the Views

Serve only a copy of the [offline example](../../examples/offline-smoke/). Keep the
private configuration, cache and state directories outside the served tree.
Use the printed directory in a second terminal for the live check.

```shell
demo="${stage:?}/demo"
mkdir "$demo" "$demo/.logs"
cp -R examples/offline-smoke/. "$demo/"
echo '{"event":"step_start","step_id":"extract","process":"demo"}' > "$demo/.logs/events.jsonl"
printf '%s\n' "$demo"
```

The example’s `needs` entries order the steps.
To see artifacts flow between steps, edit only the copy of `offline-smoke.process.md`
under `$demo`. Under `s2`, add `inputs: { source: { ref: s1.out } }` alongside `needs`.
Under `s3`, add `inputs: { source: { ref: s2.out } }`. Under `process`, alongside
`steps`, add `outputs: { result: { ref: s3.out, as: path } }`. Previewing the file
requires no process execution.

```shell
uv --config-file uv.toml run --frozen --no-sync metab serve "${demo:?}" --offline --no-open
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
Stop the server and discard the private workspace after the check.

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
