---
type: is
id: is-01mawwz409hys1e7nj3d32r1gr
title: Split verify/build from OIDC publish job in .github/workflows/publish.yml
kind: task
status: open
priority: 1
version: 1
labels: []
dependencies: []
created_at: 2026-12-27T23:21:57.512Z
updated_at: 2026-12-27T23:21:57.512Z
---
Deferred from PR #142 Review B finding B1 (High, pre-existing on main; https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523867790, https://github.com/jlevy/metaproc/pull/142#discussion_r5068574619). Location: .github/workflows/publish.yml:17-74. Currently build-and-publish runs make verify (103 dev/test packages, unlocked uvx flowmark-rs, 6,235 tests, and check_distribution.py dynamic PyPI resolution) inside the same job holding environment: pypi and permissions: id-token: write. Split into a read-only build-and-verify job (contents: read, no environment, enable-cache: false) uploading validated dist/ via SHA-pinned actions/upload-artifact and a minimal publish job (needs: build-and-verify, environment: pypi, permissions: id-token: write, contents: read) downloading dist/ via SHA-pinned actions/download-artifact and running only uv publish --trusted-publishing always; extend devtools/check_supply_chain.py to verify job topology. Waiting on dedicated release-hardening PR before tagging v0.8.0.
