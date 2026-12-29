"""Reviewed model names, defaults, and source evidence for adapter validation.

Acceptance means Metaproc preserves an identifier, not that every account, client,
or API can serve it. Pi deployment IDs come from its packaged provider catalog;
native CLI names and historical exceptions are maintained here.
"""

from __future__ import annotations

from datetime import date
from functools import cache
from importlib import resources

from pydantic import BaseModel, ConfigDict

_PI_VERTEX_ONLY_NATIVE_MODELS = frozenset(
    {
        "gemini-4-argon",
        "gemini-4-neon",
        "gemini-3.7-flash",
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3-flash-preview",
    }
)
_PI_VERTEX_ONLY_MODELS = _PI_VERTEX_ONLY_NATIVE_MODELS


class ModelCatalog(BaseModel):
    """Dated review evidence; model availability remains provider-authoritative."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reviewed_on: date
    review_interval_days: int
    sources: dict[str, tuple[str, ...]]
    defaults: dict[str, str]
    native_models: dict[str, frozenset[str]]
    lifecycle_notes: dict[str, str]


MODEL_CATALOG = ModelCatalog(
    reviewed_on=date(2026, 12, 28),
    review_interval_days=30,
    sources={
        "openai": (
            "https://learn.chatgpt.com/docs/models",
            "https://developers.openai.com/api/docs/models",
            "https://developers.openai.com/api/docs/models/gpt-6.3-astra",
            "https://developers.openai.com/api/docs/deprecations",
            "https://learn.chatgpt.com/docs/config-file/config-reference",
            "https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/models-manager/models.json",
            "https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/protocol/src/openai_models.rs",
            "https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/utils/cli/src/legacy_fields.rs",
        ),
        "anthropic": (
            "https://platform.claude.com/docs/en/models/overview",
            "https://platform.claude.com/docs/en/about-claude/model-deprecations",
            "https://code.claude.com/docs/en/model-config",
        ),
        "google": (
            "https://aistudio.google.com/docs/models",
            "https://aistudio.google.com/docs/models/gemini-helium",
            "https://aistudio.google.com/docs/deprecations",
            "https://aistudio.google.com/docs/changelog",
            "https://aistudio.google.com/docs/thinking",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/start/get-started-with-gemini-4",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/model-versions",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/4-argon",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/4-carbon",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/4-hydrogen",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-8-flash",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-7-flash",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-6-flash",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-5-flash-lite",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-1-pro",
            "https://github.com/google-gemini/gemini-cli/blob/v0.73.0/packages/core/src/config/models.ts",
        ),
        "pi": (
            "https://github.com/earendil-works/pi/tree/v1.12.0/packages/ai/src/providers",
            "https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/CHANGELOG.md",
            "https://www.npmjs.com/package/@earendil-works/pi-coding-agent/v/1.12.0",
            "https://pi.dev/schemas/models.schema.json",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/maas/use-open-models",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/maas/deepseek/deepseek-v41-flash-1017",
            "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/deprecations/open-models",
            "https://api-docs.deepseek.com/quick_start/pricing/",
            "https://platform.kimi.ai/docs/models",
        ),
    },
    # Defaults are policy choices, not aliases for the newest release. A catalog
    # refresh must not silently migrate existing workloads to another default.
    # The 2026-11-18 review moved codex-cli from gpt-5.5, which Codex retired for
    # ChatGPT sign-in on 2026-10-14, to gpt-6.1-sol. On the 2026-12-28 pins
    # (Claude Code 2.1.358 and Pi 1.12.0), the opus and sonnet moving aliases
    # resolve to claude-opus-5-6 and claude-sonnet-5-6 (the 5.6 generation).
    defaults={
        "claude-code-cli": "opus",
        "gemini-cli": "gemini-3.1-pro-preview-customtools",
        "codex-cli": "gpt-6.1-sol",
        "pi-cli": "sonnet",
    },
    native_models={
        "claude-code-cli": frozenset(
            {
                "claude-opus-5-6",
                "claude-sonnet-5-6",
                "claude-fable-5-2",
                "claude-opus-5-5",
                "claude-sonnet-5-5",
                "claude-haiku-5-5",
                "claude-fable-5-1",
                "claude-fable-5",
                "claude-opus-5",
                "claude-sonnet-5",
                "claude-opus-4-8",
                "claude-opus-4-7",
                "claude-opus-4-6",
                "claude-sonnet-4-6",
                "claude-haiku-4-5-20251001",
                "fable",
                "opus",
                "sonnet",
                "haiku",
            }
        ),
        "codex-cli": frozenset(
            {
                "gpt-6.3-astra",
                "gpt-6.2-astra",
                "gpt-6.2-sol",
                "gpt-6.1-sol",
                "gpt-6.1-terra",
                "gpt-6-astra",
                "gpt-6-sol",
                "gpt-6-luna",
                "gpt-5.6-sol",
                "gpt-5.6-terra",
                "gpt-5.6-luna",
                "gpt-5.6",
                "gpt-5.5",
                "gpt-5.5-pro",
            }
        ),
        "gemini-cli": frozenset(
            {
                "gemini-helium",
                "gemini-4-carbon",
                "gemini-4-argon",
                "gemini-4-hydrogen",
                "gemini-4-neon",
                "gemini-3.8-flash",
                "gemini-3.6-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.1-pro-preview",
                "gemini-3.1-pro-preview-customtools",
                "auto",
                "pro",
                "flash",
                "flash-lite",
            }
        ),
        # Built-in model IDs of the pinned Pi 1.12.0 client that Metaproc accepts.
        # IDs Pi does not ship on the target provider (including gemini-helium on
        # google-vertex) come from pi-models.default.json and are derived in
        # known_model_ids; adding one never needs a second allowlist edit.
        "pi-cli": frozenset(
            {
                # anthropic
                "claude-opus-5-6",
                "claude-sonnet-5-6",
                "claude-fable-5-2",
                "claude-opus-5-5",
                "claude-sonnet-5-5",
                "claude-haiku-5-5",
                "claude-fable-5-1",
                "claude-fable-5",
                "claude-opus-5",
                "claude-sonnet-5",
                "claude-opus-4-8",
                "claude-opus-4-7",
                "claude-opus-4-6",
                "claude-sonnet-4-6",
                "claude-haiku-4-5-20251001",
                "fable",
                "opus",
                "sonnet",
                "haiku",
                # openai
                "gpt-6.3-astra",
                "gpt-6.2-astra",
                "gpt-6.2-sol",
                "gpt-6.1-sol",
                "gpt-6.1-terra",
                "gpt-6-astra",
                "gpt-6-sol",
                "gpt-6-luna",
                "gpt-5.6-sol",
                "gpt-5.6-terra",
                "gpt-5.6-luna",
                "gpt-5.5",
                # google-vertex
                *_PI_VERTEX_ONLY_NATIVE_MODELS,
                "gemini-4-carbon",
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
                "gemini-3.6-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.1-pro-preview",
                "gemini-3.1-pro-preview-customtools",
                # deepseek
                "deepseek-flash",
                "deepseek-v4-pro",
            }
        ),
    },
    lifecycle_notes={
        "claude-opus-5-6": "Current Anthropic ID (2026-12-21). Requires Claude Code 2.1.354+ (pinned 2.1.358) and Pi 1.11.0+ (pinned 1.12.0), both adopted under reviewed cool-off exemptions. Enforces 30-day data retention by default on the Claude API unless an organization is confirmed for Zero Data Retention (unconfirmed ZDR requests return HTTP 400). The moving opus alias resolves here on the pinned clients.",
        "claude-sonnet-5-6": "Current Anthropic ID (2026-12-21). Requires Claude Code 2.1.354+ (pinned 2.1.358) and Pi 1.11.0+ (pinned 1.12.0). The moving sonnet alias resolves here on the pinned clients.",
        "claude-fable-5-2": "Current Anthropic ID (2026-11-09). Claude Code requires at least 2.1.321 and Pi at least 1.5.1; both pinned releases ship it.",
        "claude-opus-5-5": "Previous Opus generation (2026-09-22). Remains active on the Claude API and Claude Code; use explicit claude-opus-5-5 when ZDR clearance for Opus 5.6 is unavailable.",
        "claude-sonnet-5-5": "Previous Sonnet generation (2026-09-28). Remains active on the Claude API and Claude Code.",
        "claude-haiku-5-5": "Current Anthropic Haiku ID (2026-10-07). Claude Code requires at least 2.1.293.",
        "claude-sonnet-4-6": "Removed from Claude Code's interactive /model picker for Pro, Max and Team plans on 2026-12-17, but remains an active API model selectable via explicit --model claude-sonnet-4-6.",
        "opus": "Moving alias: Opus 5.6 in the pinned Claude Code 2.1.358 and Pi 1.12.0 clients (Opus 5.5 on Claude Code 2.1.325 and Pi 1.5.2). The claude-code-cli default; the move is recorded, not silent.",
        "sonnet": "Moving alias: Sonnet 5.6 in the pinned Claude Code 2.1.358 and Pi 1.12.0 clients (Sonnet 5.5 before). The pi-cli default; the move is recorded, not silent.",
        "fable": "Moving alias: Fable 5.2 in the pinned Claude Code 2.1.358 and Pi 1.12.0 clients.",
        "haiku": "Moving alias: Haiku 5.5 in the pinned Claude Code 2.1.358 and Pi 1.12.0 clients.",
        "gpt-6.3-astra": "Current OpenAI flagship; listed in Codex 0.177.4 presets (minimal_client_version 0.177.0, supported efforts low through persistent) and shipped as a built-in openai Responses API model in Pi 1.12.0 (1,050,000 context via modelOverrides).",
        "gpt-6.2-astra": "Released 2026-11-17; now bundled in Codex 0.177.4 presets (minimal_client_version 0.166.0) and built-in in Pi 1.12.0 (1,050,000 context via modelOverrides).",
        "gpt-6.2-sol": "Released 2026-11-17; now bundled in Codex 0.177.4 presets (minimal_client_version 0.166.0) and built-in in Pi 1.12.0 (1,050,000 context via modelOverrides).",
        "gpt-6.1-sol": "Current OpenAI ID (2026-09-29) and the codex-cli default since the 2026-11-18 review; listed in the pinned Codex 0.177.4 model presets.",
        "gpt-6.1-terra": "The OpenAI model guide requires Codex CLI 0.159.0 or later. The pinned 0.177.4 bundle includes Terra and records 0.153.0 as internal preset metadata.",
        "gpt-6-astra": "Codex presets mark it as requiring client 0.153.0 or later; the 0.177.4 pin satisfies that.",
        "gpt-5.6-sol": "Retired from Codex with ChatGPT sign-in on 2026-12-23; remains active on the OpenAI API (OPENAI_API_KEY / CODEX_API_KEY and Pi openai). Pi 1.12.0 still bundles expired promo rates, overridden in pi-models.default.json.",
        "gpt-5.6": "Documented Sol alias; retain the requested alias in argv. Follows gpt-5.6-sol: retired from Codex with ChatGPT sign-in on 2026-12-23, active on the OpenAI API.",
        "gpt-5.6-terra": "Retired from Codex with ChatGPT sign-in on 2026-12-23; remains active on the OpenAI API (OPENAI_API_KEY / CODEX_API_KEY and Pi openai).",
        "gpt-5.5": "Retired from Codex with ChatGPT sign-in on 2026-10-14; API-key use only. Former codex-cli default.",
        "gpt-5.5-pro": "API-key use only; API existence does not establish Codex account access.",
        "gemini-helium": "GA 2026-12-18 on the Gemini API (paid and free tiers; 1,048,576 context; thinking minimal through xhigh). Unknown to gemini-cli 0.73.0, which forwards it unchanged with Metaproc's HIGH thinking override. Built-in on Pi 1.12.0's google provider and packaged on google-vertex in pi-models.default.json with explicit compat flags.",
        "gemini-4-argon": "Deprecated on the Gemini Developer API on 2026-12-15: Developer API requests automatically redirect to gemini-4-carbon, which Gemini CLI's observed-model guard refuses when gemini-4-argon was requested. Vertex AI preserves exact gemini-4-argon serving until at least 2027-10-13, so Pi restricts gemini-4-argon to provider 'google-vertex'. Thinking low, medium, high; minimal returns HTTP 400. Unknown to gemini-cli 0.73.0, which forwards it unchanged.",
        "gemini-4-carbon": "GA 2026-11-10; Google's strongest model, paid tier only. Thinking low, medium, high. Unknown to gemini-cli 0.73.0, which forwards it unchanged. Built-in on Pi 1.12.0 google and google-vertex.",
        "gemini-4-hydrogen": "GA 2026-11-12; Google's recommended upgrade from 3.6/3.8 Flash. Thinking low through xhigh, default high. Unknown to gemini-cli 0.73.0, which forwards it unchanged. Built-in on Pi 1.12.0 google and google-vertex.",
        "gemini-4-neon": "GA 2026-11-18 on the paid Gemini API tier. Built-in on Pi 1.12.0 google and google-vertex; restricted in Pi to provider 'google-vertex' for exact Vertex selection. Unknown to gemini-cli 0.73.0, which forwards it unchanged.",
        "gemini-3.7-flash": "Vertex AI shuts down gemini-3.7-flash on 2027-01-28. Pi can request this exact ID on google-vertex only until that shutdown; upgrade to gemini-4-hydrogen or gemini-helium. The direct Gemini API reroutes this ID to gemini-3.8-flash.",
        "gemini-3.6-flash": "Vertex AI shuts down gemini-3.6-flash on 2027-01-28 (new and inactive projects lost Vertex access on 2026-11-19); upgrade Vertex workloads to gemini-4-hydrogen or gemini-helium. The Gemini Developer API continues to offer this GA ID.",
        "gemini-3.5-flash-lite": "Current Flash-Lite. gemini-cli 0.62.0 and later send it for gemini-3.1-flash-lite and flash-lite.",
        "gemini-3.1-pro-preview-customtools": "Public-preview endpoint on the Gemini API and Vertex (released 2026-02-23); 1,048,576-token context. The gemini-cli default.",
        "flash": "Moving gemini-cli alias: gemini-3.8-flash in 0.73.0.",
        "flash-lite": "Moving gemini-cli alias: gemini-3.5-flash-lite in 0.73.0.",
        "pro": "Moving gemini-cli alias: gemini-3.1-pro-preview through the default router in 0.73.0; results served by either Pro ID are accepted (GEMINI_ALIAS_SERVED_MODELS).",
        "auto": "Moving gemini-cli alias: routed per turn between the Pro models (-customtools with an API key) and gemini-3.8-flash in 0.73.0.",
        "removed-2026-11-18": "Dropped as retired, deprecated, or superseded: gemini-3.7-flash, gemini-3.5-flash, gemini-3.1-flash-lite, gemini-3-flash-preview, gemini-3-pro-preview, gemini-3.1-flash-lite-preview, auto-gemini-3, gpt-5.4, gpt-5.4-mini, gpt-5.3-codex-spark, and the six Vertex MaaS IDs retired 2026-10-21. gemini-cli 0.62.0 and later rewrite gemini-3.5-flash and gemini-3-flash to gemini-3.8-flash, so those IDs could not be served as requested.",
        "removed-2026-12-28": "Dropped kimi-k2.6 from pi-cli ahead of Moonshot's end-of-December K2-series shutdown (closed to new users 2026-10-31); select kimi-k3.1-pro or kimi-k3.2-flash instead. Historical pricing row retained in pricing.md.",
        "pi-cli": "Pinned Pi 1.12.0, adopted under a reviewed cool-off exemption paired with Claude Code 2.1.358 for claude-opus-5-6, claude-sonnet-5-6, gemini-helium, and semver 7.8.6 (GHSA-rfgr-cjwv-66j6). Pi resolves sonnet, opus, haiku and fable to the newest undated match: claude-sonnet-5-6, claude-opus-5-6, claude-haiku-5-5 and claude-fable-5-2.",
        "zai-org/glm-5.2-maas": "Vertex AI MaaS preview (launched 2026-08-24), global endpoint only; 45-day preview minimum availability is a floor rather than a scheduled deprecation, and no retirement is announced as of 2026-12-28 (live MaaS probe still open under mp-jnws). Pi also accepts the short ID glm-5.2-maas.",
        "deepseek-ai/deepseek-v4.1-flash-maas": "Vertex AI MaaS preview (launched 2026-10-14), global endpoint only, text and image input; 45-day preview minimum availability is a floor rather than a scheduled deprecation, and no retirement is announced as of 2026-12-28 (live MaaS probe still open under mp-jnws).",
        "deepseek-ai/deepseek-v4.1-flash-1017-maas": "Vertex AI MaaS preview launched 2026-11-16, global endpoint only. Google lists minimum preview availability through at least 2026-12-31 (a floor, not a scheduled retirement) and publishes Standard PayGo rates.",
        "deepseek-flash": "DeepSeek's current Flash name, served by DeepSeek-V4.1-Flash-1214 (upgraded from 1017 with vision/image input; 1M context, 384K max output). The legacy deepseek-v4-flash name is a retired alias and is no longer accepted.",
        "kimi-k3.2-flash": "Moonshot's Flash model on Metaproc's moonshot route (1,048,576-token context, native image and video input; $0.30 / $1.20 / $0.006 / $0.30 5-minute cache write).",
        "kimi-k3.1-pro": "Moonshot's current flagship (1,048,576-token context), on Metaproc's moonshot route; kimi-k3 is the previous generation.",
        "pi-google-vertex": "Pi preserves exact Vertex selection for gemini-4-argon (redirected to Carbon on the Developer API since 2026-12-15), gemini-4-neon, gemini-3.7-flash, gemini-3.5-flash, gemini-3.1-flash-lite and gemini-3-flash-preview on google-vertex. Gemini 3.6 and 3.7 Flash shut down on Vertex on 2027-01-28.",
        "pi-removed-2026-11-18": "Dropped from the pi-cli catalog as retired, retiring, or superseded: deepseek-v4-flash, gpt-5.4-mini, gpt-5.4-nano, and the six Vertex MaaS IDs retired 2026-10-21 with their short forms.",
    },
)


class _PiModel(BaseModel):
    id: str


class _PiProvider(BaseModel):
    models: tuple[_PiModel, ...] = ()


class _PiCatalog(BaseModel):
    providers: dict[str, _PiProvider]


@cache
def known_model_ids(adapter: str) -> frozenset[str]:
    """Known identifiers, including explicitly documented historical selections."""
    names = MODEL_CATALOG.native_models[adapter]
    if adapter != "pi-cli":
        return names
    raw = resources.files("metaproc.data").joinpath("pi-models.default.json").read_text()
    catalog = _PiCatalog.model_validate_json(raw)
    packaged = {model.id for provider in catalog.providers.values() for model in provider.models}
    # Pi's Vertex MaaS lookup accepts both publisher-qualified IDs and short IDs.
    vertex = catalog.providers.get("vertex-maas")
    if vertex is not None:
        packaged.update(model.id.rsplit("/", 1)[-1] for model in vertex.models)
    return names | packaged


class RemovedModel(BaseModel):
    """A model ID the catalog accepted before and has since dropped.

    ``adapters`` are the adapters that accepted the ID until ``removed_on``.
    ``replacement`` names the ID or IDs to select instead.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    removed_on: date
    adapters: frozenset[str]
    reason: str
    replacement: str


_REMOVED_2026_11_18 = date(2026, 11, 18)
_REMOVED_2026_12_28 = date(2026, 12, 28)
_GEMINI_REWRITTEN = "gemini-cli 0.62.0 and later rewrite it, so it could not be served as requested"
_MAAS_RETIRED = "Vertex AI retired the MaaS model 2026-10-21"
_MAAS_GLM = "zai-org/glm-5.2-maas"
_MAAS_OTHER = "zai-org/glm-5.2-maas or deepseek-ai/deepseek-v4.1-flash-maas"


def _removed(
    adapters: str, reason: str, replacement: str, *, removed_on: date = _REMOVED_2026_11_18
) -> RemovedModel:
    return RemovedModel(
        removed_on=removed_on,
        adapters=frozenset(adapters.split()),
        reason=reason,
        replacement=replacement,
    )


def _maas(qualified: str, reason: str, replacement: str) -> dict[str, RemovedModel]:
    """Tombstone a Vertex MaaS ID under its publisher-qualified and short forms."""
    short = qualified.rsplit("/", 1)[-1]
    short_replacement = " or ".join(part.rsplit("/", 1)[-1] for part in replacement.split(" or "))
    return {
        qualified: _removed("pi-cli", reason, replacement),
        short: _removed("pi-cli", reason, short_replacement),
    }


REMOVED_MODELS: dict[str, RemovedModel] = {
    "gemini-3.7-flash": _removed(
        "gemini-cli",
        "deprecated 2026-10-08; the Gemini API routes it to gemini-3.8-flash",
        "gemini-3.8-flash or gemini-4-hydrogen",
    ),
    "gemini-3.5-flash": _removed(
        "gemini-cli", "deprecated 2026-10-08; " + _GEMINI_REWRITTEN, "gemini-4-hydrogen"
    ),
    "gemini-3.1-flash-lite": _removed(
        "gemini-cli",
        "shutdown announced for 2027-05-07; " + _GEMINI_REWRITTEN,
        "gemini-3.5-flash-lite",
    ),
    "gemini-3-flash-preview": _removed("gemini-cli", "superseded preview", "gemini-3.8-flash"),
    "gemini-3-pro-preview": _removed(
        "gemini-cli", "preview shut down 2026-03-09", "gemini-3.1-pro-preview"
    ),
    "gemini-3.1-flash-lite-preview": _removed(
        "gemini-cli", "preview shut down 2026-05-25", "gemini-3.5-flash-lite"
    ),
    "auto-gemini-3": _removed("gemini-cli", "gemini-cli deprecated the alias", "auto"),
    "gpt-5.4": _removed(
        "codex-cli", "retired from Codex with ChatGPT sign-in 2026-08-31", "gpt-6.1-sol"
    ),
    "gpt-5.4-mini": _removed(
        "codex-cli pi-cli", "retired from Codex with ChatGPT sign-in 2026-08-31", "gpt-6-luna"
    ),
    "gpt-5.4-nano": _removed(
        "pi-cli", "deprecated on the OpenAI API, shutdown 2027-04-01", "gpt-6-luna"
    ),
    "gpt-5.3-codex-spark": _removed(
        "codex-cli", "Codex research preview retired 2026-09-14", "gpt-6.1-sol"
    ),
    "deepseek-v4-flash": _removed("pi-cli", "DeepSeek retired the legacy alias", "deepseek-flash"),
    "kimi-k2.6": _removed(
        "pi-cli",
        "Moonshot closed K2-series models to new users 2026-10-31 with retirement scheduled end of December 2026",
        "kimi-k3.1-pro or kimi-k3.2-flash",
        removed_on=_REMOVED_2026_12_28,
    ),
    **_maas("zai-org/glm-5-maas", _MAAS_RETIRED, _MAAS_GLM),
    **_maas("zai-org/glm-4.7-maas", _MAAS_RETIRED, _MAAS_GLM),
    **_maas(
        "deepseek-ai/deepseek-v3.2-maas", _MAAS_RETIRED, "deepseek-ai/deepseek-v4.1-flash-maas"
    ),
    **_maas("moonshotai/kimi-k2-thinking-maas", _MAAS_RETIRED, _MAAS_OTHER),
    **_maas("qwen/qwen3-235b-a22b-instruct-2507-maas", _MAAS_RETIRED, _MAAS_OTHER),
    **_maas("qwen/qwen3-coder-480b-a35b-instruct-maas", _MAAS_RETIRED, _MAAS_OTHER),
}
"""Model IDs dropped from the catalog, with why and what to select instead.

``resolve_model`` and the adapters' config validation quote an entry when they reject
its ID, so a process file or resumed run that named a model accepted by an earlier
release learns why it is refused now rather than only that it is unknown.
"""


def removed_model_note(adapter: str, model: str) -> str | None:
    """Return why *adapter* no longer accepts *model* and what replaces it, if recorded.

    ``None`` when the ID is still known to *adapter* or was never one the catalog
    removed for it.
    """
    removed = REMOVED_MODELS.get(model)
    if removed is None or adapter not in removed.adapters or model in known_model_ids(adapter):
        return None
    return (
        f"removed from Metaproc's model catalog on {removed.removed_on.isoformat()} "
        f"({removed.reason}); use {removed.replacement}"
    )


def model_route_rejection(adapter: str, model: str | None, provider: object) -> str | None:
    """Return a refusal when an explicit model is supported only on a different route."""
    if adapter == "pi-cli" and model in _PI_VERTEX_ONLY_MODELS and provider != "google-vertex":
        return f"pi-cli model {model!r} requires provider 'google-vertex' for exact model selection"
    return None


def resolve_model(adapter: str, configured: object) -> str:
    """Default omitted selections; reject unknown explicit selections without substitution.

    A rejected ID that the catalog removed names the removal and its replacement
    (``removed_model_note``).
    """
    selected = MODEL_CATALOG.defaults[adapter] if configured is None else str(configured)
    if selected not in known_model_ids(adapter):
        note = removed_model_note(adapter, selected)
        remedy = note or "choose a known model or update Metaproc's model catalog"
        raise ValueError(
            f"unknown {adapter} model {selected!r}; {remedy}. "
            "An explicit model is never replaced by the default."
        )
    return selected
