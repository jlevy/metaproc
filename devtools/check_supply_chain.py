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
DOCKER_DIGEST = re.compile(r"^docker://[^@\s]+@sha256:[0-9a-fA-F]{64}$")
STRICT_DOTTED_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")
SPECIFIER_CLAUSE = re.compile(r"^(>=|<=|==|!=|>|<)\s*([0-9]+(?:\.[0-9]+)*)$")
NPM_REGISTRY_PREFIX = "https://registry.npmjs.org/"
SHA512_PREFIX = "sha512-"
UV_COOL_OFF = "14 days"
PUBLISH_ALLOWED_TRIGGERS = frozenset({"release", "workflow_dispatch"})
BUILD_OR_VERIFY_COMMAND = re.compile(
    r"\b(?:make\s+(?:verify|test|build)|pytest|uv\b[^\n]*\bbuild)\b"
)
RELEASE_PUBLISHED_EVENT = re.compile(r"github\.event_name\s*==\s*['\"]release['\"]")
RELEASE_PUBLISHED_ACTION = re.compile(r"github\.event\.action\s*==\s*['\"]published['\"]")
UV_PUBLISH_COMMAND = re.compile(r"\buv\b[^\n]*\bpublish\b")
TRUSTED_PUBLISH_FLAG = re.compile(r"--trusted-publishing(?:=|\s+)always\b")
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


def _as_mapping(raw: object) -> dict[object, object] | None:
    return cast(dict[object, object], raw) if isinstance(raw, dict) else None


def _job_needs(raw: object) -> list[str]:
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return cast(list[str], raw)
    return []


def _job_steps(job: dict[object, object]) -> list[dict[object, object]]:
    raw = job.get("steps")
    return (
        [m for item in raw if (m := _as_mapping(item)) is not None] if isinstance(raw, list) else []
    )


def _environment_name(raw: object) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if (mapping := _as_mapping(raw)) is not None and isinstance(mapping.get("name"), str):
        return str(mapping["name"]).strip()
    return ""


def _has_action(steps: list[dict[object, object]], prefix: str) -> bool:
    return any(isinstance(u := s.get("uses"), str) and u.startswith(prefix) for s in steps)


def _has_run(steps: list[dict[object, object]], pattern: re.Pattern[str]) -> bool:
    return any(isinstance(r := s.get("run"), str) and pattern.search(r) is not None for s in steps)


def _check_publish_workflow(path: Path, text: str, errors: list[str]) -> None:
    """Enforce isolated two-job OIDC publishing invariants on publish.yml."""
    workflow = _as_mapping(yaml.safe_load(text))
    if workflow is None:
        errors.append(f"{path.name}: publish workflow must parse to a YAML mapping")
        return

    top_perms = _as_mapping(workflow.get("permissions"))
    if top_perms is None or len(top_perms) != 0:
        errors.append(f"{path.name}: publish workflow must set top-level permissions: {{}}")

    # PyYAML parses unquoted YAML 1.1 `on:` as boolean True.
    triggers = _as_mapping(workflow.get("on") if "on" in workflow else workflow.get(True))
    if triggers is None:
        errors.append(f"{path.name}: publish workflow triggers must be a mapping")
    else:
        unexpected = sorted({str(k) for k in triggers} - PUBLISH_ALLOWED_TRIGGERS)
        if unexpected:
            errors.append(f"{path.name}: publish workflow allows unexpected triggers: {unexpected}")
        release_cfg = _as_mapping(triggers.get("release"))
        if release_cfg is None or release_cfg.get("types") != ["published"]:
            errors.append(f"{path.name}: trusted publishing must run only for published releases")

    raw_jobs = _as_mapping(workflow.get("jobs"))
    if not raw_jobs:
        errors.append(f"{path.name}: publish workflow must define jobs")
        return

    jobs: dict[str, dict[object, object]] = {}
    publish_jobs: list[str] = []
    for name, raw_job in raw_jobs.items():
        job = _as_mapping(raw_job)
        if not isinstance(name, str) or job is None:
            errors.append(f"{path.name}: workflow jobs must map string names to mappings")
            continue
        jobs[name] = job
        timeout = job.get("timeout-minutes")
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
            errors.append(f"{path.name}: job '{name}' must set a positive timeout-minutes")

        for step in _job_steps(job):
            uses, with_map = step.get("uses"), _as_mapping(step.get("with")) or {}
            if isinstance(uses, str) and uses.startswith("actions/checkout@"):
                if with_map.get("persist-credentials") is not False:
                    errors.append(
                        f"{path.name}: job '{name}' actions/checkout must set "
                        f"persist-credentials: false"
                    )
            if isinstance(uses, str) and uses.startswith("astral-sh/setup-uv@"):
                if with_map.get("enable-cache") is not False:
                    errors.append(
                        f"{path.name}: job '{name}' setup-uv must set enable-cache: false"
                    )
            run_cmd = step.get("run")
            if isinstance(run_cmd, str) and UV_PUBLISH_COMMAND.search(run_cmd):
                if TRUSTED_PUBLISH_FLAG.search(run_cmd):
                    if name not in publish_jobs:
                        publish_jobs.append(name)
                else:
                    errors.append(
                        f"{path.name}: job '{name}' uv publish must set --trusted-publishing always"
                    )

    if len(publish_jobs) != 1:
        msg = (
            f"{path.name}: publish workflow requires uv trusted publishing"
            if not publish_jobs
            else f"{path.name}: publish workflow must have exactly one publish job, "
            f"found {sorted(publish_jobs)}"
        )
        errors.append(msg)
        return

    pub_name = publish_jobs[0]
    pub_job = jobs[pub_name]
    pub_steps = _job_steps(pub_job)

    for name, job in sorted(jobs.items()):
        if name == pub_name:
            continue
        perms = _as_mapping(job.get("permissions"))
        if perms is None:
            errors.append(f"{path.name}: job '{name}' must declare an explicit permissions map")
        elif perms.get("id-token") not in (None, "none"):
            errors.append(
                f"{path.name}: job '{name}' must not grant id-token permission outside "
                f"the publish job"
            )
        if _environment_name(job.get("environment")):
            errors.append(
                f"{path.name}: job '{name}' must not bind an environment outside the publish job"
            )

    pub_perms = _as_mapping(pub_job.get("permissions"))
    if pub_perms is None or pub_perms.get("id-token") != "write":
        errors.append(f"{path.name}: trusted publishing requires id-token: write on '{pub_name}'")
    elif set(pub_perms) != {"id-token"}:
        errors.append(f"{path.name}: publish job '{pub_name}' must grant only id-token: write")
    if _environment_name(pub_job.get("environment")) != "pypi":
        errors.append(f"{path.name}: publish job '{pub_name}' must bind environment: pypi")

    pub_if = pub_job.get("if")
    forbidden_if = ("workflow_dispatch", "||", "always(", "failure(", "cancelled(")
    if (
        not isinstance(pub_if, str)
        or RELEASE_PUBLISHED_EVENT.search(pub_if) is None
        or RELEASE_PUBLISHED_ACTION.search(pub_if) is None
        or any(tok in pub_if for tok in forbidden_if)
    ):
        errors.append(
            f"{path.name}: publish job '{pub_name}' must gate execution to published release "
            f"events only"
        )

    if _has_action(pub_steps, "actions/checkout@"):
        errors.append(f"{path.name}: publish job '{pub_name}' must not check out the repository")
    if _has_run(pub_steps, BUILD_OR_VERIFY_COMMAND):
        errors.append(
            f"{path.name}: publish job '{pub_name}' must not run verify, test, or build commands"
        )
    if not _has_action(pub_steps, "actions/download-artifact@"):
        errors.append(
            f"{path.name}: publish job '{pub_name}' must download verified artifacts via "
            f"actions/download-artifact"
        )

    upstream_names = _job_needs(pub_job.get("needs"))
    if not upstream_names:
        errors.append(f"{path.name}: publish job '{pub_name}' must declare needs on a verify job")
        return

    has_verified_upstream = False
    for upstream in upstream_names:
        if upstream == pub_name or upstream not in jobs:
            errors.append(
                f"{path.name}: publish job '{pub_name}' needs unknown or invalid job '{upstream}'"
            )
            continue
        up_job = jobs[upstream]
        if up_job.get("permissions") != {"contents": "read"}:
            errors.append(
                f"{path.name}: upstream job '{upstream}' must have read-only permissions "
                f"({{'contents': 'read'}})"
            )
        up_steps = _job_steps(up_job)
        if _has_run(up_steps, BUILD_OR_VERIFY_COMMAND) and _has_action(
            up_steps, "actions/upload-artifact@"
        ):
            has_verified_upstream = True

    if not has_verified_upstream:
        errors.append(
            f"{path.name}: publish job '{pub_name}' must depend on a read-only verify/build job "
            f"that uploads distributions via actions/upload-artifact"
        )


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
        _check_publish_workflow(path, text, errors)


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
