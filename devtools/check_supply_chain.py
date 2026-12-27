"""Check cross-file supply-chain invariants not covered by standard tools."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import cast

import yaml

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
SHA256_HEX = re.compile(r"^[0-9a-fA-F]{64}$")
DOCKER_DIGEST = re.compile(r"^docker://[^@\s]+@sha256:[0-9a-fA-F]{64}$")
STRICT_DOTTED_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")
SPECIFIER_CLAUSE = re.compile(r"^(>=|<=|==|!=|>|<)\s*([0-9]+(?:\.[0-9]+)*)$")
NPM_REGISTRY_PREFIX = "https://registry.npmjs.org/"
SHA512_PREFIX = "sha512-"
UV_COOL_OFF = "14 days"
TOOLCHAIN_SCRIPT = "devtools/ensure-toolchain.sh"
SETUP_UV_ACTION = "astral-sh/setup-uv"
WORKFLOWS_REQUIRING_SETUP_UV = {"ci.yml", "ci.yaml", "publish.yml", "publish.yaml"}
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
    required_version = config.get("required-version")
    if not isinstance(required_version, str) or not required_version.strip():
        errors.append("uv.toml must declare a nonempty required-version")
    if config.get("no-build") is not True:
        errors.append("uv.toml must set no-build to true")
    python_version = root / ".python-version"
    if not python_version.is_file() or not python_version.read_text(encoding="utf-8").strip():
        errors.append(".python-version must exist and be nonempty")


def _version_key(version: str) -> tuple[int, ...]:
    """Numeric release tuple for comparison, ignoring any pre-release suffix."""
    release = re.match(r"[0-9]+(?:\.[0-9]+)*", version.strip())
    return tuple(int(part) for part in release.group(0).split(".")) if release else ()


def _satisfies(version: str, specifier: str) -> bool:
    """Check a concrete version against a comma-separated specifier set.

    The pin is deliberately allowed to sit anywhere inside the declared range rather
    than being forced to equal its floor: the range says which uv line the lockfile is
    valid for, while the pin selects the newest release in that line that has cleared
    the cool-off. Supports the operators uv.toml actually uses and fails closed on
    malformed versions or specifiers.
    """
    stripped_version = version.strip()
    if STRICT_DOTTED_VERSION.fullmatch(stripped_version) is None:
        return False
    got = _version_key(stripped_version)
    if not got:
        return False
    clauses = [part.strip() for part in specifier.split(",")]
    if not clauses:
        return False
    for clause in clauses:
        op_match = SPECIFIER_CLAUSE.fullmatch(clause)
        if op_match is None:
            return False
        op, want_text = op_match.group(1), op_match.group(2)
        want = _version_key(want_text)
        if not want:
            return False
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


def _extract_bootstrap_uv_pin(root: Path, errors: list[str]) -> tuple[str | None, str | None]:
    """Read UV_VERSION and its x86_64 Linux SHA-256 checksum from ensure-toolchain.sh."""
    script = root / TOOLCHAIN_SCRIPT
    if not script.is_file():
        errors.append(f"{TOOLCHAIN_SCRIPT} must exist")
        return None, None
    text = script.read_text(encoding="utf-8")
    declared_uv = re.search(r'^UV_VERSION="([^"]+)"', text, re.MULTILINE)
    uv_version = declared_uv.group(1).strip() if declared_uv is not None else None
    if not uv_version:
        errors.append(f"{TOOLCHAIN_SCRIPT} must declare UV_VERSION")
        uv_version = None
    linux_match = re.search(
        r'^\s*x86_64-unknown-linux-gnu\)\s*echo\s+"([^"]+)"\s*;;',
        text,
        re.MULTILINE,
    )
    linux_checksum = linux_match.group(1).strip() if linux_match is not None else None
    if not linux_checksum or SHA256_HEX.fullmatch(linux_checksum) is None:
        errors.append(
            f"{TOOLCHAIN_SCRIPT} must declare a valid 64-hex x86_64-unknown-linux-gnu uv checksum"
        )
        linux_checksum = None
    return uv_version, linux_checksum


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
    raw_uv_required = uv_config.get("required-version")
    uv_required = raw_uv_required.strip() if isinstance(raw_uv_required, str) else ""
    declared_uv = re.search(r'^UV_VERSION="([^"]+)"', text, re.MULTILINE)
    if declared_uv is None:
        errors.append(f"{TOOLCHAIN_SCRIPT} must declare UV_VERSION")
    elif not uv_required:
        errors.append("uv.toml must declare a nonempty required-version")
    elif not _satisfies(declared_uv.group(1), uv_required):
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


def _is_pinned_action_ref(use: str) -> bool:
    if use.startswith("./"):
        return True
    if use.startswith("docker://"):
        return DOCKER_DIGEST.fullmatch(use) is not None
    return "@" in use and FULL_SHA.fullmatch(use.rsplit("@", 1)[1]) is not None


def _check_setup_uv_step(
    workflow_name: str,
    job_name: str,
    step: dict[object, object],
    expected_version: str | None,
    expected_checksum: str | None,
    errors: list[str],
) -> None:
    """Assert a workflow's astral-sh/setup-uv step matches ensure-toolchain.sh."""
    with_raw = step.get("with")
    if not isinstance(with_raw, dict):
        errors.append(
            f"{workflow_name} ({job_name}): {SETUP_UV_ACTION} must specify with.version and with.checksum"
        )
        return
    with_map = cast(dict[object, object], with_raw)

    version = with_map.get("version")
    if not isinstance(version, str) or not version.strip():
        errors.append(f"{workflow_name} ({job_name}): {SETUP_UV_ACTION} must specify version")
    elif expected_version is not None and version.strip() != expected_version:
        errors.append(
            f"{workflow_name} ({job_name}): {SETUP_UV_ACTION} version {version.strip()!r} "
            f"must match {TOOLCHAIN_SCRIPT} UV_VERSION {expected_version!r}"
        )

    checksum = with_map.get("checksum")
    if not isinstance(checksum, str) or SHA256_HEX.fullmatch(checksum.strip()) is None:
        errors.append(
            f"{workflow_name} ({job_name}): {SETUP_UV_ACTION} must specify a 64-hex checksum"
        )
    elif expected_checksum is not None and checksum.strip() != expected_checksum:
        errors.append(
            f"{workflow_name} ({job_name}): {SETUP_UV_ACTION} checksum {checksum.strip()!r} "
            f"must match {TOOLCHAIN_SCRIPT} x86_64-unknown-linux-gnu checksum {expected_checksum!r}"
        )


def _check_workflows(root: Path, errors: list[str]) -> None:
    expected_uv_version, expected_uv_checksum = _extract_bootstrap_uv_pin(root, errors)
    workflow_paths = sorted((root / ".github" / "workflows").glob("*.y*ml"))
    if not workflow_paths:
        errors.append(".github/workflows must contain at least one workflow file")
        return

    for path in workflow_paths:
        text = path.read_text(encoding="utf-8")
        try:
            parsed: object = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            errors.append(f"{path.name}: failed to parse workflow YAML: {exc}")
            continue
        if not isinstance(parsed, dict):
            errors.append(f"{path.name}: workflow must parse to a YAML mapping")
            continue
        workflow = cast(dict[object, object], parsed)
        jobs_raw = workflow.get("jobs")
        if not isinstance(jobs_raw, dict) or not jobs_raw:
            errors.append(f"{path.name}: workflow must declare at least one job")
            continue
        jobs = cast(dict[object, object], jobs_raw)

        mutable: list[str] = []
        setup_uv_steps = 0
        for job_key, job_raw in jobs.items():
            job_name = str(job_key)
            if not isinstance(job_raw, dict):
                errors.append(f"{path.name} ({job_name}): job definition must be a mapping")
                continue
            job = cast(dict[object, object], job_raw)
            job_use = job.get("uses")
            if isinstance(job_use, str) and not _is_pinned_action_ref(job_use):
                mutable.append(job_use)
            steps_raw = job.get("steps")
            if not isinstance(steps_raw, list):
                continue
            for step_raw in steps_raw:
                if not isinstance(step_raw, dict):
                    continue
                step = cast(dict[object, object], step_raw)
                step_use = step.get("uses")
                if not isinstance(step_use, str):
                    continue
                if not _is_pinned_action_ref(step_use):
                    mutable.append(step_use)
                if step_use.split("@", 1)[0] == SETUP_UV_ACTION:
                    setup_uv_steps += 1
                    _check_setup_uv_step(
                        path.name,
                        job_name,
                        step,
                        expected_uv_version,
                        expected_uv_checksum,
                        errors,
                    )

        if mutable:
            errors.append(f"{path.name}: GitHub Actions must use full commit SHAs: {mutable}")
        if path.name in WORKFLOWS_REQUIRING_SETUP_UV and setup_uv_steps == 0:
            errors.append(f"{path.name}: expected at least one {SETUP_UV_ACTION} step")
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
