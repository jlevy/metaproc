# Publishing

Metaproc versions come from Git tags.
Publishing is performed by the two-job `publish.yml` workflow with PyPI trusted
publishing; no long-lived PyPI token belongs in the repository.
The read-only `build-and-verify` job runs `make verify`, checks tag ancestry and release
documentation, records distribution SHA-256 digests, and uploads `dist/`. The
checkout-free `publish` job holds `environment: pypi` and `id-token: write` only for
published GitHub Releases, verifies the downloaded digests against the build outputs,
and publishes those exact files.

## First-Time PyPI Setup

Create a pending trusted publisher for:

- PyPI project: `metaproc`
- GitHub owner: `jlevy`
- GitHub repository: `metaproc`
- workflow: `publish.yml`
- environment: `pypi`

The repository must be public before the first trusted-publisher release when required
by the selected PyPI configuration.
Confirm the complete public-hygiene and distribution gates before changing visibility.

The first public release is `v0.2.0`. No `v0.1.0` tag or PyPI distribution was
published; `0.1.0` appeared only in pre-release documentation and must not be published
retroactively.

## Release Checklist

1. Update local `main` and confirm the worktree is clean.

2. Run the complete gate:

   ```shell
   make verify
   ```

3. Confirm CI is green for the exact commit to be tagged, and optionally rehearse the
   release build and verification job on `main` before tagging:

   ```shell
   gh workflow run publish.yml --ref main
   ```

   Manual `workflow_dispatch` runs only `build-and-verify` (read-only) and never invokes
   the `publish` job.

4. Review changes since the previous release and choose a semantic version.

5. Write release notes following `tbd guidelines release-notes-guidelines`. Describe the
   aggregate user-visible delta, compatibility notes, and shipped Agent Skill or
   process-content changes.
   Past notes live in [releases/](project/releases/). End with a concrete compare link.

6. Create and push a `vX.Y.Z` tag at the exact commit verified in step 3. If the tag
   already exists, check that its remote target matches that commit before resuming.
   Stop if the tag points to a different commit.

   ```shell
   git tag vX.Y.Z <verified-main-sha>
   git push origin refs/tags/vX.Y.Z
   git ls-remote --tags origin refs/tags/vX.Y.Z 'refs/tags/vX.Y.Z^{}'
   gh release create vX.Y.Z --verify-tag --title vX.Y.Z --notes-file <notes>
   ```

   The `build-and-verify` job checks out that exact tag, rejects non-semantic tags or
   tags not on `origin/main`, verifies that `CHANGELOG.md` has a `## [X.Y.Z]` section,
   `docs/project/releases/vX.Y.Z.md` is present and non-empty, and the derived package
   version matches, runs `make verify`, and hands the digest-verified `dist/` artifact
   to the isolated `publish` job.

7. Watch the `Publish to PyPI` workflow through completion.

8. Verify the published metadata and files on PyPI, including the AGPL license, Python
   classifiers, source and issue links, release notes, and the wheel and source
   distribution SHA-256 digests against the `sha256sum` output in the workflow log.

9. Run isolated smoke tests against the released version:

   ```shell
   uvx metaproc@X.Y.Z --help
   uvx metaproc@X.Y.Z --version
   uvx metaproc@X.Y.Z skill metaproc
   uvx metaproc@X.Y.Z env --template
   ```

## Failure Handling

PyPI releases are immutable.
If publication succeeds with a defective artifact, fix the defect and publish a new
patch version; do not delete and reuse the version.

If `build-and-verify` succeeded and `publish` fails because of a transient PyPI error,
recover without rebuilding by re-running the failed job while the 7-day verified `dist`
artifact is still retained:

```shell
gh run rerun <run-id> --failed
```

If the workflow fails before publication for any other reason, fix the workflow or
trusted-publisher configuration on a branch, rerun `make verify`, and create the release
only from the validated commit.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
