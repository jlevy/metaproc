"""Pi CLI adapter — JSON mode (Phase 2b).

Provider metadata (env var names, labels, credential detection) lives in
`metaproc/config/providers.py`. To add a new provider, edit that file —
this adapter discovers new providers automatically via
`providers_with_api_keys()`.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any, cast

from metaproc.adapters.base import (
    AuthStatus,
    ConfigRejection,
    parse_jsonl_event,
    resolve_templates,
)
from metaproc.adapters.cli_version import (
    CliVersionMismatch,
    CliVersionSpec,
    check_cli_version,
)
from metaproc.cloud.gcp.resolve_token import resolve_gcp_token
from metaproc.config.env_vars import MetaprocEnv
from metaproc.config.model_catalog import model_route_rejection, removed_model_note, resolve_model
from metaproc.config.providers import provider_by_name, providers_with_api_keys
from metaproc.settings import (
    PI_DEFAULT_MODEL,
    PI_DEFAULT_PROVIDER,
    PI_VALID_MODELS,
    PI_VALID_PROVIDERS,
)

log = logging.getLogger(__name__)


def _unknown_model_reason(adapter: str, value: object) -> str:
    """Name an unknown model, with its retirement and replacement when recorded."""
    note = removed_model_note(adapter, str(value))
    return f"unknown {adapter} model {value!r}" + (f"; {note}" if note else "")


PINNED_PI_CODING_AGENT_VERSION = "1.12.0"
# Pi ships no shrinkwrap since 1.0.2, so its third-party dependencies float. The
# release-age gate keeps the 14-day cool-off for them; only the exact-pinned
# first-party `@earendil-works` packages are exempt (see SUPPLY-CHAIN-SECURITY.md).
PI_CLI_INSTALL_HINT = (
    "Install: npm install -g --ignore-scripts --min-release-age=14 "
    "--min-release-age-exclude='@earendil-works/*' "
    f"@earendil-works/pi-coding-agent@{PINNED_PI_CODING_AGENT_VERSION}"
)


class PiCliVersionMismatch(CliVersionMismatch):
    """Raised when the on-PATH ``pi`` binary does not match the pin."""


_PI_VERSION_SPEC = CliVersionSpec(
    label="Pi",
    cli_path="pi",
    expected=PINNED_PI_CODING_AGENT_VERSION,
    exception=PiCliVersionMismatch,
)


def _pi_version_drift() -> str | None:
    """Return a drift message if the on-PATH ``pi`` mismatches the pin, else None.
    Non-blocking: drift is surfaced as a prominent warning, not a hard error.

    Distinct from pi's own internal ``PI_SKIP_VERSION_CHECK``; set
    ``METAPROC_SKIP_PI_VERSION_CHECK=1`` to bypass this metaproc-side check.
    """
    skip = MetaprocEnv.METAPROC_SKIP_PI_VERSION_CHECK.read_str(default="").lower()
    return check_cli_version(_PI_VERSION_SPEC, skip=skip in ("1", "true", "yes"))


_PI_ALLOWED_KEYS = frozenset(
    {
        "api_key",
        "append_system_prompt",
        "cache",
        "estimated_process_rss_bytes",
        "estimated_process_rss_mb",
        "host_max_concurrency",
        "initial_memory_budget_fraction",
        "max_budget_usd",
        "model",
        "no_session_persistence",
        "output_format",
        "provider",
        "thinking",
        "timeout_s",
        "tool_choice",
        "tools",
        "verbose",
    }
)

# FIXME: Replace per-adapter tool maps with abstract capability definitions
# (fs.read, fs.write, shell, web.search, etc.) as proposed in rev3 design
# Section 13.1. Process specs should declare capabilities; adapters declare
# which capabilities they support and how they map to vendor tool names.
# See: src/metaproc/docs/metaproc-design.md

# Map canonical (Claude-style) tool names to Pi equivalents.
# Tools without a Pi equivalent are silently dropped.
_TOOL_MAP: dict[str, str] = {
    "Read": "read",
    "Write": "write",
    "Edit": "edit",
    "Bash": "bash",
    "Grep": "grep",
    "Glob": "find",
}

PI_AVAILABLE_TOOLS = frozenset({"read", "bash", "edit", "write", "grep", "find", "ls"})

# Pi 0.99.0 and later load a built-in MCP extension by default. It connects the
# servers in `~/.pi/agent/mcp.json` or a trusted project's `.pi/mcp.json`, keeps
# their tools alongside a `--tools` allowlist, and can enable `codemode` and
# `tool_search` for them. `--no-mcp` restores the tool isolation of the 0.84.2
# client, where the allowlist was the whole tool surface. Unlike `--no-extensions`,
# it leaves operator-installed extensions alone.
_PI_ISOLATION_FLAGS: tuple[str, ...] = ("--no-mcp",)


def _build_pi_flags(
    merged_config: dict[str, object],
    variables: dict[str, str],
) -> list[str]:
    """Build CLI flags for ``pi --mode json -p`` from merged config."""
    flags: list[str] = []

    # Provider
    provider = merged_config.get("provider") or PI_DEFAULT_PROVIDER
    provider_str = str(provider)
    model = resolve_model("pi-cli", merged_config.get("model"))
    if reason := model_route_rejection("pi-cli", model, provider_str):
        raise ValueError(reason)
    if provider_str in PI_VALID_PROVIDERS:
        flags.extend(["--provider", provider_str])
    else:
        log.warning(
            "pi-cli: unknown provider %r; falling back to %r",
            provider_str,
            PI_DEFAULT_PROVIDER,
        )
        flags.extend(["--provider", PI_DEFAULT_PROVIDER])

    # Model
    flags.extend(["--model", model])

    # Thinking level
    thinking = merged_config.get("thinking")
    if thinking:
        flags.extend(["--thinking", str(thinking)])

    # Tools — map canonical names to Pi equivalents, drop unsupported
    tools = merged_config.get("tools")
    if tools:
        if isinstance(tools, list):
            mapped: list[str] = []
            for t in cast("list[Any]", tools):
                name = str(t)
                pi_name = _TOOL_MAP.get(name, name.lower())
                if pi_name in PI_AVAILABLE_TOOLS:
                    mapped.append(pi_name)
                else:
                    log.debug("pi-cli: dropping unsupported tool %r", name)
            if mapped:
                # Deduplicate while preserving order
                seen: set[str] = set()
                unique: list[str] = []
                for x in mapped:
                    if x not in seen:
                        seen.add(x)
                        unique.append(x)
                flags.extend(["--tools", ",".join(unique)])
        else:
            flags.extend(["--tools", str(tools)])

    # System prompt
    append_system_prompt = merged_config.get("append_system_prompt")
    if append_system_prompt:
        resolved = resolve_templates(str(append_system_prompt), variables)
        flags.extend(["--append-system-prompt", resolved])

    # tool_choice: recognized at the adapter layer so process specs can declare
    # intent. Pi's pi-ai provider library supports the option, but the pinned
    # `pi` binary exposes no --tool-choice flag, environment variable, setting,
    # or models.json field that routes it into stream options. Checked at Pi
    # 1.12.0: `toolChoice` appears only in the provider stream code. The `pi` bin
    # is `dist/bundle/cli.js`, which inlines pi-ai; audit `dist/bundle/chunks/`
    # or the source at the release tag, not the library modules in `dist/core/`.
    # We record the declaration and a warning; when Pi adds the flag upstream,
    # flip the log call below to flags.extend([...]).
    tool_choice = merged_config.get("tool_choice")
    if tool_choice:
        log.warning(
            "pi-cli: tool_choice=%r declared but pi-cli does not yet expose it "
            "via CLI; intent recorded, invocation proceeds without the override",
            tool_choice,
        )

    # Verbose
    if merged_config.get("verbose"):
        flags.append("--verbose")

    return flags


_pi_binary_cache: str | None = None


def resolve_pi_binary() -> str:
    """Public wrapper around the cached pi-binary resolver."""
    return _resolve_pi_binary()


def _resolve_pi_binary() -> str:
    """Resolve the absolute path of the ``pi`` CLI binary.

    Cached for the process lifetime. Raises FileNotFoundError with a
    diagnostic message (listing directories searched and the effective
    PATH) if the binary can't be found — container bootstrap issues on
    GCP Batch workers were previously surfacing as opaque
    ``FileNotFoundError: 'pi'`` from asyncio subprocess execvp with no
    way to tell whether PATH was wrong or the binary was genuinely
    missing.
    """
    global _pi_binary_cache  # noqa: PLW0603
    if _pi_binary_cache is not None:
        return _pi_binary_cache
    found = shutil.which("pi")
    if not found:
        candidates = [
            "/usr/local/bin/pi",
            "/usr/bin/pi",
            "/opt/venv/bin/pi",
            str(Path.home() / ".local" / "bin" / "pi"),
        ]
        for cand in candidates:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                found = cand
                break
    if not found:
        path_env = os.environ.get("PATH", "<unset>")
        raise FileNotFoundError(
            "pi CLI binary not found via PATH or known install locations. "
            f"PATH={path_env}. "
            f"{PI_CLI_INSTALL_HINT}"
        )
    _pi_binary_cache = found
    log.info("pi-cli: resolved pi binary to %s", found)
    return found


def resolve_gcloud_token() -> str:
    """Return a valid GCP access token — delegates to cloud.gcp.resolve_token."""

    return resolve_gcp_token()


class PiCliAdapter:
    """Adapter for Pi coding agent CLI (``pi``) — JSON mode (Phase 2b)."""

    adapter_type: str = "pi-cli"
    short_name: str = "pi-cli"
    default_model: str | None = PI_DEFAULT_MODEL

    def preflight(self) -> str | None:
        # Plan-time prerequisite check: surface any `pi` version drift at launch
        # (as a prominent warning, not a block) rather than mid-DAG.
        return _pi_version_drift()

    def build_command(
        self,
        prompt_file: Path,
        merged_config: dict[str, object],
        variables: dict[str, str],
    ) -> list[str]:
        _pi_version_drift()
        flags = _build_pi_flags(merged_config, variables)
        pi_binary = _resolve_pi_binary()
        # `no_session_persistence` is read here rather than ignored. `--no-session` was
        # passed unconditionally, so the key was accepted by the allow-list and never
        # consulted: a spec asking for session persistence was silently overridden.
        # That is the same shape the Gemini adapter now rejects outright. Pi can express
        # the behavior, so honor it. The default stays stateless -- only an explicit
        # `false` keeps sessions -- matching how `claude_cli` treats the same key.
        session_flags = (
            [] if merged_config.get("no_session_persistence") is False else ["--no-session"]
        )
        return [
            pi_binary,
            "--mode",
            "json",
            "-p",
            f"@{prompt_file}",
            *session_flags,
            *_PI_ISOLATION_FLAGS,
            *flags,
        ]

    def validate_config(self, merged_config: dict[str, object]) -> list[ConfigRejection]:
        rejections: list[ConfigRejection] = []
        for key, value in merged_config.items():
            if key not in _PI_ALLOWED_KEYS:
                rejections.append(
                    ConfigRejection(key=key, reason=f"{key!r} is not supported by pi-cli")
                )
                continue
            if key == "provider" and str(value) not in PI_VALID_PROVIDERS:
                rejections.append(
                    ConfigRejection(key=key, reason=f"unknown pi-cli provider {value!r}")
                )
            if key == "model":
                model = str(value)
                reason = model_route_rejection("pi-cli", model, merged_config.get("provider"))
                if model not in PI_VALID_MODELS:
                    reason = _unknown_model_reason("pi-cli", value)
                if reason:
                    rejections.append(ConfigRejection(key=key, reason=reason))
        return rejections

    def prepare_env(
        self,
        env: dict[str, str],
        merged_config: dict[str, object],
    ) -> dict[str, str]:
        env = dict(env)
        # Skip version check to avoid startup delays
        env["PI_SKIP_VERSION_CHECK"] = "1"
        # Pi 1.7.0 removed install telemetry and the `PI_TELEMETRY` switch, so
        # this is a harmless no-op on the pinned 1.12.0 binary and keeps older
        # installed Pi binaries from sending install telemetry. `PI_OFFLINE` is
        # deliberately not set: it would also stop Pi from fetching the `fd` and
        # `rg` binaries its find and grep tools need on hosts that lack them.
        env["PI_TELEMETRY"] = "0"
        api_key = merged_config.get("api_key")
        if api_key:
            provider = str(merged_config.get("provider") or PI_DEFAULT_PROVIDER)
            provider_spec = provider_by_name(provider)
            if provider_spec is not None and provider_spec.api_key_env is not None:
                env[provider_spec.api_key_env.name] = str(api_key)
            elif provider == "vertex-maas":
                # The packaged provider's apiKey command reads this variable.
                # Keeping the token out of argv prevents process-list disclosure.
                env["METAPROC_PI_API_KEY"] = str(api_key)
            else:
                raise ValueError(
                    "pi-cli: api_key cannot be injected safely for provider "
                    f"{provider!r}; use the provider's documented environment variable"
                )
        return env

    def working_directory(self, _merged_config: dict[str, object]) -> Path | None:
        return None

    def parse_result_event(self, line: str) -> dict[str, object] | None:
        """Detect ``agent_end`` event in Pi JSON mode JSONL output."""
        return parse_jsonl_event(line, "agent_end")

    def check_auth(self) -> AuthStatus:
        cli_path = shutil.which("pi")

        if not cli_path:
            return AuthStatus(
                adapter_type=self.adapter_type,
                cli_found=False,
                cli_path=None,
                credentials_found=False,
                auth_mode="none",
                details="pi CLI not found on PATH",
                setup_hint=PI_CLI_INSTALL_HINT,
            )

        # Pi credential resolution order:
        # 1. --api-key CLI override (not checked here — runtime only)
        # 2. auth.json (stored credentials from `pi /login`)
        # 3. Environment variables per provider
        # 4. Custom provider keys

        # Check for auth.json (stored credentials from `pi /login`)
        auth_json = Path.home() / ".pi" / "agent" / "auth.json"
        if auth_json.exists():
            return AuthStatus(
                adapter_type=self.adapter_type,
                cli_found=True,
                cli_path=cli_path,
                credentials_found=True,
                auth_mode="auth-json",
                details=f"Stored credentials found at {auth_json}",
                setup_hint="",
            )

        # Check for provider API keys via the central provider registry.
        # Adding a new provider's env var should be a one-line edit to
        # metaproc/config/providers.py — never to this loop.
        providers_found: list[str] = [
            spec.name for spec in providers_with_api_keys() if spec.credentials_present()
        ]
        if MetaprocEnv.GOOGLE_CLOUD_PROJECT.read_str(default=None):
            providers_found.append("vertex-ai")

        if providers_found:
            return AuthStatus(
                adapter_type=self.adapter_type,
                cli_found=True,
                cli_path=cli_path,
                credentials_found=True,
                auth_mode=f"api-key ({', '.join(providers_found)})",
                details=f"Credentials found for: {', '.join(providers_found)}",
                setup_hint="",
            )

        env_var_names = sorted(
            spec.api_key_env.name
            for spec in providers_with_api_keys()
            if spec.api_key_env is not None
        )
        return AuthStatus(
            adapter_type=self.adapter_type,
            cli_found=True,
            cli_path=cli_path,
            credentials_found=False,
            auth_mode="none",
            details="No provider credentials found",
            setup_hint=(
                "Set one of: "
                + ", ".join(env_var_names)
                + "; or run `pi /login` to store credentials"
            ),
        )

    def auth_info(self) -> str:
        lines = [
            "Pi CLI auth modes (checked in order):",
            "",
            "  1. auth.json:  run `pi /login` to store credentials",
        ]
        idx = 2
        for spec in providers_with_api_keys():
            assert spec.api_key_env is not None  # narrow for type-checker
            lines.append(f"  {idx}. {spec.label:<10} export {spec.api_key_env.name}=...")
            idx += 1
        lines.append(f"  {idx}. Vertex AI:  export GOOGLE_CLOUD_PROJECT=...")
        return "\n".join(lines) + "\n"

    def bootstrap(self, home: Path) -> None:  # pyright: ignore[reportUnusedParameter]
        return None
