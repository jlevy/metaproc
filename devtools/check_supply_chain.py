"""Check cross-file supply-chain invariants not covered by standard tools."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_NPMRC_SETTINGS = {
    "engine-strict=true",
    "ignore-scripts=true",
    "min-release-age=14",
    "package-lock=true",
    "save-exact=true",
}
NPM_ENGINE_RANGE = ">=11.10.0 <12"
DIRECT_DEPENDENCY_FIELDS = ("dependencies", "devDependencies", "optionalDependencies")
EXACT_NPM_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
FULL_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
DOCKER_DIGEST = re.compile(r"^docker://[^@\s]+@sha256:[0-9a-fA-F]{64}$")
NPM_REGISTRY_PREFIX = "https://registry.npmjs.org/"
SHA512_PREFIX = "sha512-"
UV_COOL_OFF = "14 days"
# Every locked Python package comes from PyPI, as every npm package comes from
# NPM_REGISTRY_PREFIX. A local directory or flat index also locks as a `registry`.
UV_REGISTRY = "https://pypi.org/simple"
# Where every sdist and wheel that uv.lock records must be downloaded from. A lock entry
# keeps its PyPI `source` when only an artifact URL is edited, and `uv sync --locked`
# then installs whatever that URL serves under the recorded hash.
PYPI_FILES_PREFIX = "https://files.pythonhosted.org/packages/"
# uv adds these build requirements without recording them in uv.lock, so neither the
# lock rules below nor `uv lock --check` would see a source from outside PyPI there.
UV_UNLOCKED_BUILD_DEPENDENCIES = "extra-build-dependencies"
# Other uv build-execution and index/link settings that either inject unlocked build
# behavior or redirect resolution away from PyPI (including unlocked `--no-project`
# wheel smoke runs).
UV_FORBIDDEN_BUILD_AND_INDEX_KEYS = (
    "extra-build-variables",
    "no-build-isolation",
    "no-build-isolation-package",
    "allow-insecure-host",
    "index",
    "default-index",
    "index-url",
    "extra-index-url",
    "find-links",
    "pip",
)
SHA256_LOCK_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
ISO8601_UTC_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
# A uv source other than PyPI gets no cool-off and ships nothing a user installs, so one
# is allowed only as a git commit, and only while a comment line directly above the
# `[tool.uv.sources]` header names its package and the tracked issue that removes it,
# for example `# supply-chain: allow-non-registry-source xflock until mp-1234`. The
# allowance covers that package's git source pinned to a full commit SHA, and nothing
# else: not a URL, a path, a branch or a tag.
ALLOW_NON_REGISTRY_SOURCE = re.compile(
    r"#\s*supply-chain:\s*allow-non-registry-source\s+(?P<name>[A-Za-z0-9._-]+)"
    r"\s+until\s+[a-z][a-z0-9]*-[0-9a-z]{4,}\b.*"
)
UV_SOURCES_HEADER = "[tool.uv.sources]"
# An array-of-tables header that no pyproject.toml uses, written in place of a line to
# learn whether TOML reads that line as a comment rather than as part of a string.
_COMMENT_PROBE = "supply-chain-comment-probe"
# `name==version`, where the version has no `*`: `==1.*` is a prefix match, a range.
EXACT_BUILD_REQUIREMENT = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?==[0-9][^\s,;@*]*$"
)
TOOLCHAIN_SCRIPT = "devtools/ensure-toolchain.sh"
AGENT_HOOK_CONFIGS = (".claude/settings.json", ".codex/hooks.json")
# tbd generates each of these hook scripts once per agent, writing byte-identical
# copies. Nothing but this check keeps a hand edit to one copy from drifting.
AGENT_SCRIPT_PAIRS = (
    (".claude/scripts/ensure-gh-cli.sh", ".codex/ensure-gh-cli.sh"),
    (".claude/scripts/tbd-session.sh", ".codex/tbd-session.sh"),
    (".claude/hooks/tbd-closing-reminder.sh", ".codex/tbd-closing-reminder.sh"),
)


def _read_json(path: Path) -> dict[str, object]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError(f"{path.name} must contain a JSON object")
    return cast(dict[str, object], value)


def _string_map(data: dict[str, object], field: str) -> dict[str, str]:
    return cast(dict[str, str], data.get(field, {}))


def _check_npm(root: Path, errors: list[str]) -> None:
    npmrc = set((root / ".npmrc").read_text(encoding="utf-8").splitlines())
    missing = sorted(REQUIRED_NPMRC_SETTINGS - npmrc)
    if missing:
        errors.append(f".npmrc is missing required settings: {missing}")

    package = _read_json(root / "package.json")
    if package.get("private") is not True:
        errors.append("package.json must set private to true")
    engines = _string_map(package, "engines")
    if not engines.get("node"):
        errors.append("package.json must declare a nonempty node engine")
    if engines.get("npm") != NPM_ENGINE_RANGE:
        errors.append(f"package.json must require npm {NPM_ENGINE_RANGE}")
    pins: list[str] = []
    for name in (".nvmrc", ".node-version"):
        path = root / name
        if not path.is_file():
            errors.append(f"{name} must exist")
            continue
        pins.append(path.read_text(encoding="utf-8").strip())
    if len(pins) == 2 and (not all(pins) or len(set(pins)) != 1):
        errors.append(".nvmrc and .node-version must match and be nonempty")

    for field in DIRECT_DEPENDENCY_FIELDS:
        dependencies = _string_map(package, field)
        for name, spec in dependencies.items():
            if EXACT_NPM_VERSION.fullmatch(spec) is None:
                errors.append(f"package.json {field}.{name} must use an exact version")

    lock = _read_json(root / "package-lock.json")
    packages_value = lock.get("packages")
    if not isinstance(packages_value, dict):
        errors.append("package-lock.json must contain a packages object")
        return
    packages = cast(dict[object, object], packages_value)
    for package_path, entry_value in packages.items():
        if package_path == "":
            continue
        if not isinstance(package_path, str) or not isinstance(entry_value, dict):
            errors.append("package-lock.json package entries must be objects")
            continue
        entry = cast(dict[str, object], entry_value)
        if not str(entry.get("resolved", "")).startswith(NPM_REGISTRY_PREFIX):
            errors.append(
                f"package-lock.json {package_path} must resolve from {NPM_REGISTRY_PREFIX}"
            )
        if not str(entry.get("integrity", "")).startswith(SHA512_PREFIX):
            errors.append(f"package-lock.json {package_path} must have sha512 integrity")


def _check_uv(root: Path, errors: list[str]) -> None:
    config = tomllib.loads((root / "uv.toml").read_text(encoding="utf-8"))
    if config.get("exclude-newer") != UV_COOL_OFF:
        errors.append(f"uv.toml must set exclude-newer to {UV_COOL_OFF}")
    _check_exclude_newer_package("uv.toml", config.get("exclude-newer-package"), errors)
    _check_unlocked_build_dependencies("uv.toml", config, errors)
    _check_uv_sources(root, errors)


def _check_exclude_newer_package(where: str, raw_overrides: object, errors: list[str]) -> None:
    """Validate package-scoped cool-off ceilings as non-future ISO-8601 UTC timestamps."""
    if raw_overrides is None:
        return
    if not isinstance(raw_overrides, dict):
        errors.append(f"{where} [exclude-newer-package] must be a table of UTC timestamps")
        return
    now = datetime.now(tz=UTC)
    for pkg, value in cast(dict[object, object], raw_overrides).items():
        if not isinstance(pkg, str) or not pkg:
            errors.append(f"{where} [exclude-newer-package] package name {pkg!r} must be a string")
            continue
        if not isinstance(value, str) or ISO8601_UTC_TIMESTAMP.fullmatch(value) is None:
            errors.append(
                f"{where} [exclude-newer-package] {pkg} must be a UTC timestamp "
                f"(YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
            )
            continue
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            errors.append(
                f"{where} [exclude-newer-package] {pkg} has invalid UTC timestamp {value!r}"
            )
            continue
        if parsed > now:
            errors.append(
                f"{where} [exclude-newer-package] {pkg} timestamp {value!r} must not be in the future"
            )


def _check_unlocked_build_dependencies(
    where: str, uv_settings: dict[str, object], errors: list[str]
) -> None:
    """Fail on unlocked build-execution settings and custom index/link overrides."""
    if uv_settings.get(UV_UNLOCKED_BUILD_DEPENDENCIES):
        errors.append(
            f"{where} {UV_UNLOCKED_BUILD_DEPENDENCIES} must be empty: uv does not lock "
            "these build requirements, so no lock check covers where they come from"
        )
    for key in UV_FORBIDDEN_BUILD_AND_INDEX_KEYS:
        if key in uv_settings and (key in ("default-index", "index-url") or bool(uv_settings[key])):
            errors.append(
                f"{where} {key} must not be set: unlocked build settings and custom "
                "index/link overrides bypass the PyPI-only supply-chain policy"
            )


def _check_uv_sources(root: Path, errors: list[str]) -> None:
    """Every Python dependency resolves from PyPI unless an allow comment names its git pin.

    The counterpart of the npm rule above. A ``[tool.uv.sources]`` entry, or a ``uv.lock``
    package other than this project whose source is not ``registry = UV_REGISTRY``, fails
    unless an allow comment directly above ``[tool.uv.sources]`` names the package (see
    ``ALLOW_NON_REGISTRY_SOURCE``). An allowed package passes only as a git source pinned
    to a full commit SHA, locked at that commit, or as a PyPI package. Every sdist and
    wheel the lock records must come from ``PYPI_FILES_PREFIX`` and carry a valid
    ``sha256:`` digest. Build requirements must be a non-empty list of exact
    ``name==version`` pins with no ``backend-path``, and neither ``uv.toml`` nor
    ``[tool.uv]`` may set unlocked build settings or custom index/link overrides. The
    check does not ask the registry whether a release exists, so it needs no network.
    """
    pyproject_text = (root / "pyproject.toml").read_text(encoding="utf-8")
    pyproject = tomllib.loads(pyproject_text)
    allowed = _allowed_non_registry_sources(pyproject_text, existing_keys=pyproject)
    hint = (
        "or pin it to a full commit SHA as a git source named in a "
        f"`# supply-chain: allow-non-registry-source <name> until <issue>` comment line "
        f"directly above {UV_SOURCES_HEADER}"
    )
    tool = cast(dict[str, object], pyproject.get("tool", {}))
    uv = cast(dict[str, object], tool.get("uv", {}))
    for cool_off_key in ("exclude-newer", "exclude-newer-package"):
        if cool_off_key in uv:
            errors.append(
                f"pyproject.toml [tool.uv] {cool_off_key} must not be set: "
                "uv.toml owns cool-off policy"
            )
    _check_unlocked_build_dependencies("pyproject.toml [tool.uv]", uv, errors)
    sources = cast(dict[str, object], uv.get("sources", {}))
    # The uv.lock source each allowed git pin must lock as.
    pinned: dict[str, str] = {}
    for name, spec in sources.items():
        entries = cast(list[object], spec) if isinstance(spec, list) else [spec]
        pins = [_git_pin(entry) for entry in entries]
        if name in allowed and len(pins) == 1 and pins[0] is not None:
            pinned[name] = pins[0]
            continue
        errors.append(f"pyproject.toml [tool.uv.sources] {name} must resolve from PyPI, {hint}")

    project = cast(dict[str, object], pyproject.get("project", {}))
    project_name = project.get("name")
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    seen_self = 0
    for package_value in cast(list[object], lock.get("package", [])):
        if not isinstance(package_value, dict):
            continue
        package = cast(dict[str, object], package_value)
        name = str(package.get("name", ""))
        source = package.get("source", {})
        if name == project_name:
            seen_self += 1
            if seen_self > 1:
                errors.append(f"uv.lock {name} appears more than once for the root project")
            if source not in ({"editable": "."}, {"virtual": "."}) or _has_artifacts(package):
                errors.append(
                    f"uv.lock {name} must use editable or virtual local source '.' "
                    "with no external artifacts"
                )
            continue

        artifact_entries = _package_artifact_entries(name, package, errors)
        for kind, entry in artifact_entries:
            if not isinstance(entry, dict):
                errors.append(
                    f"uv.lock {name} {kind} {entry!r} must be downloaded from {PYPI_FILES_PREFIX}"
                )
                continue
            entry_dict = cast(dict[str, object], entry)
            location = entry_dict.get("url", entry_dict)
            if not (isinstance(location, str) and location.startswith(PYPI_FILES_PREFIX)):
                errors.append(
                    f"uv.lock {name} {kind} {location!r} must be downloaded from "
                    f"{PYPI_FILES_PREFIX}"
                )
            digest = entry_dict.get("hash")
            if not (isinstance(digest, str) and SHA256_LOCK_HASH.fullmatch(digest)):
                errors.append(f"uv.lock {name} {kind} must declare a valid sha256 hash")

        if source == {"registry": UV_REGISTRY}:
            if not artifact_entries:
                errors.append(f"uv.lock {name} must declare at least one sdist or wheel artifact")
            continue
        if name in pinned and source == {"git": pinned[name]}:
            continue
        errors.append(f"uv.lock {name} must resolve from {UV_REGISTRY}, {hint}")

    build_system_raw = pyproject.get("build-system")
    if not isinstance(build_system_raw, dict):
        errors.append("pyproject.toml must declare a [build-system] table")
        return
    build_system = cast(dict[str, object], build_system_raw)
    if "backend-path" in build_system:
        errors.append("pyproject.toml [build-system] must not set backend-path")
    requires_raw = build_system.get("requires")
    if not isinstance(requires_raw, list) or not requires_raw:
        errors.append(
            "pyproject.toml [build-system] requires must be a non-empty list of exact "
            "name==version pins"
        )
        return
    for requirement in cast(list[object], requires_raw):
        if not isinstance(requirement, str) or not EXACT_BUILD_REQUIREMENT.fullmatch(
            requirement.strip()
        ):
            errors.append(
                f"pyproject.toml [build-system] requires {requirement!r} must be an exact "
                "name==version pin"
            )


def _has_artifacts(package: dict[str, object]) -> bool:
    return package.get("sdist") is not None or bool(package.get("wheels"))


def _package_artifact_entries(
    name: str, package: dict[str, object], errors: list[str]
) -> list[tuple[str, object]]:
    """Collect raw ``sdist`` and ``wheels`` entries from a ``uv.lock`` package table."""
    artifacts: list[tuple[str, object]] = []
    if "sdist" in package:
        artifacts.append(("sdist", package["sdist"]))
    if "wheels" in package:
        wheels = package["wheels"]
        if not isinstance(wheels, list):
            errors.append(f"uv.lock {name} wheels must be a list")
        else:
            artifacts.extend(("wheel", wheel) for wheel in cast(list[object], wheels))
    return artifacts


def _git_pin(entry: object) -> str | None:
    """The uv.lock source of a ``[tool.uv.sources]`` entry that pins a git commit, if it is one.

    Only ``{ git = "https://...", rev = "<full SHA>" }`` qualifies: a branch, a tag, a
    short SHA, a subdirectory or any other key leaves the reviewed commit open.
    """
    if not isinstance(entry, dict):
        return None
    pin = cast(dict[str, object], entry)
    git, rev = pin.get("git"), pin.get("rev")
    if set(pin) != {"git", "rev"} or not isinstance(git, str) or not isinstance(rev, str):
        return None
    if (
        "\\" in git
        or any(c in git for c in "?#@")
        or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in git)
        or not FULL_SHA.fullmatch(rev)
    ):
        return None
    parsed = urlsplit(git)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query != ""
        or parsed.fragment != ""
    ):
        return None
    return f"{git}?rev={rev}#{rev}"


def _comment_probe_key(existing_keys: Mapping[str, object]) -> str:
    candidate = _COMMENT_PROBE
    suffix = 0
    while candidate in existing_keys:
        suffix += 1
        candidate = f"{_COMMENT_PROBE}-{suffix}"
    return candidate


def _allowed_non_registry_sources(
    pyproject_text: str, *, existing_keys: Mapping[str, object] | None = None
) -> set[str]:
    """The package names that allow comments directly above ``[tool.uv.sources]`` name.

    Only the run of comment lines that ends at the header counts, and only a line that
    TOML reads as a comment: text inside a multi-line string allows nothing. Lines end
    only where TOML's do, at LF or CRLF: ``str.splitlines`` would also split at U+0085,
    U+2028 and U+2029, which TOML reads as ordinary characters, and so let allow text
    that follows a key on the same line pass as a comment line.
    """
    probe_key = _comment_probe_key(existing_keys or {})
    lines = [line.removesuffix("\r") for line in pyproject_text.split("\n")]
    allowed: set[str] = set()
    for header, line in enumerate(lines):
        if line.strip() != UV_SOURCES_HEADER:
            continue
        above = header - 1
        while above >= 0 and lines[above].lstrip().startswith("#"):
            match = ALLOW_NON_REGISTRY_SOURCE.fullmatch(lines[above].strip())
            if match is not None and _is_toml_comment(lines, above, probe_key):
                allowed.add(match.group("name"))
            above -= 1
    return allowed


def _is_toml_comment(lines: list[str], index: int, probe_key: str = _COMMENT_PROBE) -> bool:
    """Whether TOML reads ``lines[index]`` as a comment rather than as string content.

    The line is replaced with an array-of-tables header using a key absent from the
    original document: outside a string that adds a top-level key, and inside one it is
    only text.
    """
    probed = [*lines[:index], f"[[{probe_key}]]", *lines[index + 1 :]]
    try:
        return probe_key in tomllib.loads("\n".join(probed))
    except tomllib.TOMLDecodeError:
        return False


def _version_key(version: str) -> tuple[int, ...]:
    """Numeric release tuple for comparison, ignoring any pre-release suffix."""
    release = re.match(r"[0-9]+(?:\.[0-9]+)*", version.strip())
    return tuple(int(part) for part in release.group(0).split(".")) if release else ()


def _satisfies(version: str, specifier: str) -> bool:
    """Check a concrete version against a comma-separated specifier set.

    The pin is deliberately allowed to sit anywhere inside the declared range rather
    than being forced to equal its floor: the range says which uv line the lockfile is
    valid for, while the pin selects the newest release in that line that has cleared
    the cool-off. Supports the operators uv.toml actually uses.
    """
    got = _version_key(version)
    for clause in (part.strip() for part in specifier.split(",")):
        if not clause:
            continue
        op_match = re.match(r"(>=|<=|==|!=|>|<)\s*(.+)", clause)
        if op_match is None:
            return False
        op, want_text = op_match.group(1), op_match.group(2)
        want = _version_key(want_text)
        # Compare on equal length so "0.12.3" < "0.13" rather than the reverse.
        width = max(len(got), len(want))
        left = got + (0,) * (width - len(got))
        right = want + (0,) * (width - len(want))
        ok = {
            ">=": left >= right,
            "<=": left <= right,
            "==": left == right,
            "!=": left != right,
            ">": left > right,
            "<": left < right,
        }[op]
        if not ok:
            return False
    return True


def _check_toolchain_bootstrap(root: Path, errors: list[str]) -> None:
    """Keep the session bootstrap pinned to the same toolchain as the repository.

    The bootstrap carries its own version constants because it also carries the
    matching download checksums. Asserting them against the canonical pins turns a
    half-finished version bump into a failed gate instead of an agent session that
    silently installs the wrong toolchain.
    """
    script = root / TOOLCHAIN_SCRIPT
    if not script.is_file():
        errors.append(f"{TOOLCHAIN_SCRIPT} must exist")
        return
    text = script.read_text(encoding="utf-8")

    node_pin = (root / ".node-version").read_text(encoding="utf-8").strip()
    declared_node = re.search(r'^NODE_VERSION="([^"]+)"', text, re.MULTILINE)
    if declared_node is None:
        errors.append(f"{TOOLCHAIN_SCRIPT} must declare NODE_VERSION")
    elif declared_node.group(1) != node_pin:
        errors.append(
            f"{TOOLCHAIN_SCRIPT} NODE_VERSION {declared_node.group(1)} must match "
            f".node-version {node_pin} (update the pinned checksums too)"
        )

    uv_config = tomllib.loads((root / "uv.toml").read_text(encoding="utf-8"))
    uv_required = str(uv_config.get("required-version", "")).strip()
    declared_uv = re.search(r'^UV_VERSION="([^"]+)"', text, re.MULTILINE)
    if declared_uv is None:
        errors.append(f"{TOOLCHAIN_SCRIPT} must declare UV_VERSION")
    elif uv_required and not _satisfies(declared_uv.group(1), uv_required):
        errors.append(
            f"{TOOLCHAIN_SCRIPT} UV_VERSION {declared_uv.group(1)} must satisfy the "
            f"uv.toml required-version {uv_required} (update the pinned checksums too)"
        )

    # Every supported agent must run the same bootstrap first, or one agent's
    # sessions start without a toolchain. Order is part of the contract: the tbd
    # hook that follows needs the npx this bootstrap installs, so a regeneration
    # that reinstalls the agent hooks ahead of it has to fail the gate.
    for config_path in AGENT_HOOK_CONFIGS:
        path = root / config_path
        if not path.is_file():
            errors.append(f"{config_path} must exist")
            continue
        commands = _session_start_commands(path)
        if not any(TOOLCHAIN_SCRIPT in command for command in commands):
            errors.append(f"{config_path} must run {TOOLCHAIN_SCRIPT} on SessionStart")
        elif TOOLCHAIN_SCRIPT not in commands[0]:
            errors.append(
                f"{config_path} must run {TOOLCHAIN_SCRIPT} as its first SessionStart "
                f"hook; the hooks that follow need the toolchain it installs"
            )


def _check_agent_script_copies(root: Path, errors: list[str]) -> None:
    """Keep each agent's copy of a generated hook script identical to its twin.

    `tbd setup --auto` regenerates both copies together, so they agree as generated.
    A hand edit to one is the case this catches: it would leave the two agents running
    different code from files that are supposed to be the same, and nothing else in the
    repository compares them. The fix for a real difference is to re-run
    `tbd setup --auto` rather than to copy one file over the other by hand.
    """
    for left, right in AGENT_SCRIPT_PAIRS:
        left_path, right_path = root / left, root / right
        missing = [name for name, p in ((left, left_path), (right, right_path)) if not p.is_file()]
        if missing:
            errors.extend(f"{name} must exist" for name in missing)
            continue
        if left_path.read_bytes() != right_path.read_bytes():
            errors.append(
                f"{left} and {right} must be byte-identical; regenerate both with "
                f"`tbd setup --auto` instead of editing one copy"
            )


def _session_start_commands(path: Path) -> list[str]:
    """The SessionStart hook commands of an agent config, in the order they run."""
    matchers = _read_json(path).get("hooks", {})
    if not isinstance(matchers, dict):
        return []
    commands: list[str] = []
    for matcher in matchers.get("SessionStart", []) or []:
        if not isinstance(matcher, dict):
            continue
        for hook in matcher.get("hooks", []) or []:
            if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                commands.append(hook["command"])
    return commands


def _check_workflows(root: Path, errors: list[str]) -> None:
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        uses = re.findall(r"^\s*-?\s*uses:\s+([^\s#]+)", text, re.MULTILINE)
        mutable: list[str] = []
        for use in uses:
            if use.startswith("./"):
                continue
            if use.startswith("docker://"):
                if DOCKER_DIGEST.fullmatch(use) is None:
                    mutable.append(use)
                continue
            if "@" not in use or FULL_SHA.fullmatch(use.rsplit("@", 1)[1]) is None:
                mutable.append(use)
        if mutable:
            errors.append(f"{path.name}: GitHub Actions must use full commit SHAs: {mutable}")
        if path.name not in {"publish.yml", "publish.yaml"}:
            continue
        if "publish --trusted-publishing" not in text:
            errors.append(f"{path.name}: publish workflow requires uv trusted publishing")
        if re.search(r"^\s*workflow_dispatch\s*:", text, re.MULTILINE) is not None:
            errors.append(f"{path.name}: publish workflow must not allow workflow_dispatch")
        if re.search(r"types:\s*\[\s*published\s*\]", text) is None:
            errors.append(f"{path.name}: trusted publishing must run only for published releases")
        if re.search(r"^\s*id-token:\s*write\s*(?:#.*)?$", text, re.MULTILINE) is None:
            errors.append(f"{path.name}: trusted publishing requires id-token: write")
        if re.search(r"^\s*environment:\s*\S+", text, re.MULTILINE) is None:
            errors.append(f"{path.name}: trusted publishing requires an environment")


def verify_supply_chain(root: Path = ROOT) -> None:
    """Raise with all repository supply-chain policy violations."""
    errors: list[str] = []
    _check_npm(root, errors)
    _check_uv(root, errors)
    _check_toolchain_bootstrap(root, errors)
    _check_agent_script_copies(root, errors)
    _check_workflows(root, errors)
    if errors:
        raise RuntimeError("Supply-chain policy violations:\n- " + "\n- ".join(errors))


def main() -> int:
    verify_supply_chain()
    print("Supply-chain checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
