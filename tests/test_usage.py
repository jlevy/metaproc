"""Tests for metaproc.logutil.usage — usage and cost tracking."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any, cast

import pytest
from typer.testing import CliRunner

import metaproc.logutil.usage as usage_module
from metaproc.cli import app
from metaproc.io import fmf_read
from metaproc.logutil.parsing import LogFile
from metaproc.logutil.usage import (
    UsageStats,
    _DualCostAccum,
    aggregate_usage,
    compute_cost,
    estimate_list_cost,
    extract_gemini_usage,
    load_pricing,
    sum_claude_usage,
    sum_codex_usage,
    sum_pi_usage,
    write_usage_report,
)
from metaproc.models.usage import _cost_view_dict
from metaproc.plugins.discovery import get_plugin_registry

_PRICING_DOC_PATH = Path(__file__).resolve().parents[1] / "src" / "metaproc" / "data" / "pricing.md"
_COMPARISON_TABLE_HEADER = (
    "| Model | Provider | Input | Norm | Output | Cache Read | Cache Write | Source |"
)
_NORM_BASE_INPUT_PER_1M = 0.28  # deepseek-chat direct-API input price
# Rows that duplicate another row's rate card: a same-priced endpoint, an alias,
# and a dated ID that adapters report verbatim.
_TABLE_OMITTED_MODELS = {
    "gemini-3.1-pro-preview-customtools",
    "gpt-5.6",
    "claude-haiku-4-5-20251001",
}
# Derived from the central provider registry so adding a new provider in
# metaproc/config/providers.py is a one-place change. The pricing table
# does not include providers that have no rows in pricing.md (e.g. the
# pi-cli cloud-vendor names: vertex, azure, bedrock); the comparison-table
# build skips those naturally because they don't appear in the YAML.
from metaproc.config.providers import provider_labels as _provider_labels  # noqa: E402

_PROVIDER_LABELS = _provider_labels()
_MODEL_DISPLAY_NAMES = {
    "glm-5-maas": "glm-5",
    "kimi-k2-thinking-maas": "kimi-k2-thinking",
    "deepseek-v3.2-maas": "deepseek-v3.2",
    "qwen3-235b-a22b-instruct-2507-maas": "qwen3-235b",
    "qwen3-coder-480b-a35b-instruct-maas": "qwen3-coder-480b",
}


def _format_price_cell(value: float | None) -> str:
    if value is None:
        return "--"

    rendered = f"{value:.5f}".rstrip("0").rstrip(".")
    if "." not in rendered:
        rendered = f"{rendered}.00"
    elif len(rendered.rsplit(".", 1)[1]) == 1:
        rendered = f"{rendered}0"
    return f"${rendered}"


def _parse_markdown_link(markdown: str) -> tuple[str, str]:
    match = re.fullmatch(r"\[(?P<label>[^\]]+)\]\((?P<url>[^)]+)\)", markdown)
    if not match:
        msg = f"invalid markdown link: {markdown}"
        raise AssertionError(msg)
    return match.group("label"), match.group("url")


def _parse_comparison_table(content: str) -> list[dict[str, str]]:
    lines = content.splitlines()
    start = lines.index(_COMPARISON_TABLE_HEADER)
    rows: list[dict[str, str]] = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        rows.append(
            {
                "model": cells[0],
                "provider": cells[1],
                "input": cells[2],
                "norm": cells[3],
                "output": cells[4],
                "cache_read": cells[5],
                "cache_write": cells[6],
                "source": cells[7],
            }
        )
    return rows


def _build_expected_comparison_rows(meta: dict[str, Any]) -> list[dict[str, Any]]:
    sortable_rows: list[tuple[Any, int, dict[str, Any]]] = []
    insertion_order = 0

    for provider_name, provider_data in meta["providers"].items():
        for model_name, model_data in provider_data["models"].items():
            if model_name in _TABLE_OMITTED_MODELS:
                continue

            prices = model_data.get("list_price", model_data["actual_price"])
            source_url = model_data.get("list_source_url", model_data["source_url"])
            input_price = prices.get("input_per_1m")
            norm_cell = (
                f"{input_price / _NORM_BASE_INPUT_PER_1M:.2f}x" if input_price is not None else "--"
            )
            row = {
                "model": _MODEL_DISPLAY_NAMES.get(model_name, model_name),
                "provider": _PROVIDER_LABELS[provider_name],
                "input": _format_price_cell(input_price),
                "norm": norm_cell,
                "output": _format_price_cell(prices.get("output_per_1m")),
                "cache_read": _format_price_cell(prices.get("cache_read_per_1m")),
                "cache_write": _format_price_cell(prices.get("cache_write_per_1m")),
                "source": source_url,
            }
            sortable_rows.append((prices["output_per_1m"], insertion_order, row))
            insertion_order += 1

    sortable_rows.sort(key=lambda item: (-item[0], item[1]))
    return [row for _, _, row in sortable_rows]


# ── UsageStats ──────────────────────────────────────────────────


class TestUsageStats:
    def test_defaults(self) -> None:
        s = UsageStats()
        assert s.input_tokens == 0
        assert s.cost_usd == 0.0
        assert s.cost_is_estimated is False
        assert s.total_tokens == 0

    def test_iadd(self) -> None:
        a = UsageStats(input_tokens=100, output_tokens=50, cost_usd=1.0, steps=1)
        b = UsageStats(
            input_tokens=200,
            output_tokens=100,
            cost_usd=2.0,
            cost_is_estimated=True,
            steps=1,
        )
        a += b
        assert a.input_tokens == 300
        assert a.output_tokens == 150
        assert a.cost_usd == 3.0
        assert a.cost_is_estimated is True
        assert a.steps == 2

    def test_iadd_preserves_estimated_flag(self) -> None:
        a = UsageStats(cost_is_estimated=True)
        b = UsageStats(cost_is_estimated=False)
        a += b
        assert a.cost_is_estimated is True

    def test_iadd_carries_forward_model_and_provider(self) -> None:
        a = UsageStats(input_tokens=100)
        b = UsageStats(input_tokens=200, model="opus", provider="anthropic")
        a += b
        assert a.model == "opus"
        assert a.provider == "anthropic"
        # Once set, doesn't get overwritten by a later addition
        c = UsageStats(input_tokens=50, model="sonnet", provider="google")
        a += c
        assert a.model == "opus"
        assert a.provider == "anthropic"

    def test_total_tokens(self) -> None:
        s = UsageStats(
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=200,
            cache_write_tokens=10,
        )
        assert s.total_tokens == 360


# ── Pricing ─────────────────────────────────────────────────────


class TestPricing:
    def test_load_pricing_from_frontmatter(self) -> None:
        """pricing.md YAML frontmatter is parsed correctly into flat model dict."""
        pricing = load_pricing()
        # Anthropic model present with correct structure
        assert "claude-opus-4-6" in pricing
        assert pricing["claude-opus-4-6"]["actual_price"]["input_per_1m"] == 5.0
        assert pricing["claude-opus-4-6"]["provider"] == "anthropic"
        # Google model present
        assert "gemini-3.1-pro-preview" in pricing
        assert pricing["gemini-3.1-pro-preview"]["actual_price"]["input_per_1m"] == 2.0
        assert pricing["gemini-3-flash-preview"]["provider"] == "google"
        # Vertex MaaS model present with public actual pricing
        assert "glm-5-maas" in pricing
        assert pricing["glm-5-maas"]["provider"] == "vertex-maas"
        assert pricing["glm-5-maas"]["actual_price"]["input_per_1m"] == 1.0
        assert "list_price" not in pricing["glm-5-maas"]
        # deepseek-v3.2-maas list_price tracks DeepSeek's direct-API rate.
        # As of 2026-05-23, the direct API rolled V3.2 into the V4-Flash alias
        # chain (deepseek-chat → v4-flash non-thinking), so list_price is
        # V4-Flash's $0.14 cache-miss input. See pricing.md note on v3.2-maas.
        assert pricing["deepseek-v3.2-maas"]["list_price"]["input_per_1m"] == 0.14

    def test_compute_cost_known_model(self) -> None:
        pricing = load_pricing()
        stats = UsageStats(
            input_tokens=1_000_000,
            output_tokens=100_000,
            cache_read_tokens=500_000,
            model="claude-opus-4-6",
        )
        cost = compute_cost(stats, pricing)
        # 1M * 5/1M + 100K * 25/1M + 500K * 0.5/1M = 5 + 2.5 + 0.25 = 7.75
        assert abs(cost - 7.75) < 0.001

    def test_default_list_estimates_reuse_a_private_price_table(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(usage_module, "_default_estimate_pricing", None, raising=False)
        default_loads = 0

        def track_load() -> dict[str, dict[str, Any]]:
            nonlocal default_loads
            default_loads += 1
            return load_pricing()

        monkeypatch.setattr(usage_module, "load_pricing", track_load)
        stats = UsageStats(input_tokens=1_000_000, model="gemini-4-neon", has_token_usage=True)

        assert estimate_list_cost(stats) == 3.0
        assert estimate_list_cost(stats) == 3.0
        assert default_loads == 1

        custom = load_pricing()
        custom[stats.model]["actual_price"]["input_per_1m"] = 9.0
        assert estimate_list_cost(stats, custom) == 9.0
        assert estimate_list_cost(stats) == 3.0
        assert load_pricing()[stats.model]["actual_price"]["input_per_1m"] == 3.0
        assert default_loads == 1

    def test_compute_cost_unknown_model(self) -> None:
        pricing = load_pricing()
        stats = UsageStats(input_tokens=1000, model="unknown-model-xyz")
        cost = compute_cost(stats, pricing)
        assert cost == 0.0

    def test_compute_cost_org_prefixed_model(self) -> None:
        """Pi CLI reports models with org prefix like 'some-org/claude-sonnet-4-6'."""
        pricing = load_pricing()
        stats = UsageStats(
            input_tokens=1_000_000,
            output_tokens=100_000,
            model="some-org/claude-sonnet-4-6",
        )
        # Should find via basename stripping and compute a real cost.
        cost = compute_cost(stats, pricing)
        # 1M * 3/1M + 100K * 15/1M = 3 + 1.5 = 4.5
        assert abs(cost - 4.5) < 0.001

    def test_compute_cost_with_cache_write(self) -> None:
        pricing = load_pricing()
        stats = UsageStats(
            input_tokens=0,
            output_tokens=0,
            cache_write_tokens=1_000_000,
            model="claude-opus-4-6",
        )
        cost = compute_cost(stats, pricing)
        # 1M * 6.25/1M = 6.25
        assert abs(cost - 6.25) < 0.001

    def test_compute_cost_list_prices_vertex_maas(self) -> None:
        """List prices use vendor API rates when they differ from Vertex rates."""
        pricing = load_pricing()
        stats = UsageStats(
            input_tokens=1_000_000,
            output_tokens=100_000,
            model="deepseek-v3.2-maas",
        )
        actual = compute_cost(stats, pricing)
        # 1M * 0.56/1M + 100K * 1.68/1M = 0.56 + 0.168 = 0.728
        assert abs(actual - 0.728) < 0.001

        list_cost = compute_cost(stats, pricing, use_list_prices=True)
        # 1M * 0.14/1M + 100K * 0.28/1M = 0.14 + 0.028 = 0.168
        # (list_price updated 2026-05-23 to V4-Flash rates after the
        # deepseek-chat → v4-flash alias rollup retired V3.2 direct pricing.)
        assert abs(list_cost - 0.168) < 0.001

    def test_compute_cost_list_prices_fallback(self) -> None:
        """Models without list_* fields fall back to actual rates."""
        pricing = load_pricing()
        stats = UsageStats(
            input_tokens=1_000_000,
            output_tokens=100_000,
            model="claude-opus-4-6",
        )
        actual = compute_cost(stats, pricing)
        list_cost = compute_cost(stats, pricing, use_list_prices=True)
        # Anthropic has no list_* fields — list == actual
        assert abs(actual - list_cost) < 0.001

    @pytest.mark.parametrize("model", ["gemini-3.6-flash", "gemini-3.7-flash", "gemini-3.8-flash"])
    def test_introductory_rate_is_actual_and_standard_rate_is_list(self, model: str) -> None:
        """Gemini 3.6/3.7/3.8 Flash retain their introductory rates through 2026-12-31."""
        pricing = load_pricing()
        stats = UsageStats(
            input_tokens=1_000_000,
            output_tokens=100_000,
            cache_read_tokens=1_000_000,
            model=model,
            has_token_usage=True,
        )
        # 1M * 0.75 + 100K * 3.75 + 1M * 0.075 per 1M
        assert compute_cost(stats, pricing) == pytest.approx(1.2)
        # 1M * 1.50 + 100K * 7.50 + 1M * 0.15 per 1M
        assert estimate_list_cost(stats, pricing) == pytest.approx(2.4)

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-fable-5-2",
            "gpt-6.3-astra",
            "gpt-6.1-sol",
            "gpt-6.2-sol",
            "gemini-helium",
            "gemini-4-argon",
            "gemini-4-hydrogen",
            "gemini-3.1-pro-preview-customtools",
            "deepseek-flash",
            "kimi-k3.2-flash",
            "zai-org/glm-5.2-maas",
            "deepseek-ai/deepseek-v4.1-flash-maas",
        ],
    )
    def test_current_models_have_nonzero_prices(self, model: str) -> None:
        """Defaults and current models price as the IDs adapters report them."""
        pricing = load_pricing()
        stats = UsageStats(input_tokens=1_000_000, output_tokens=1_000_000, model=model)
        assert compute_cost(stats, pricing) > 0

    def test_alias_and_dated_rows_track_their_targets(self) -> None:
        """Rows keyed by an alias or dated ID carry their target's rate card."""
        pricing = load_pricing()
        for alias, target in (
            ("gpt-5.6", "gpt-5.6-sol"),
            ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
            ("deepseek-v4-flash", "deepseek-flash"),
        ):
            assert pricing[alias]["actual_price"] == pricing[target]["actual_price"]
            assert pricing[alias].get("list_price") == pricing[target].get("list_price")

    @pytest.mark.parametrize("model", ["gemini-4-argon", "gemini-4-carbon"])
    def test_gemini_4_argon_and_carbon_bill_standard_rates_after_promo(self, model: str) -> None:
        """After 2026-11-30, Gemini 4 Argon and Carbon store standard rates as actual_price."""
        pricing = load_pricing()
        assert "list_price" not in pricing[model]
        assert pricing[model]["actual_price"] == {
            "input_per_1m": 4.00,
            "output_per_1m": 20.00,
            "cache_read_per_1m": 0.20,
            "cache_write_per_1m": 0.0,
        }
        stats = UsageStats(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            model=model,
            has_token_usage=True,
        )
        # 4.00 + 20.00 + 0.20 standard rate for both actual and list fallback.
        assert compute_cost(stats, pricing) == pytest.approx(24.20)
        assert estimate_list_cost(stats, pricing) == pytest.approx(24.20)

    @pytest.mark.parametrize("model", ["gpt-5.6-sol", "gpt-5.6"])
    def test_gpt_5_6_sol_and_alias_bill_standard_rates_after_promo(self, model: str) -> None:
        """After 2026-11-30, GPT-5.6 Sol and its gpt-5.6 alias bill OpenAI standard <=272K rates."""
        pricing = load_pricing()
        assert "list_price" not in pricing[model]
        assert pricing[model]["actual_price"] == {
            "input_per_1m": 5.00,
            "output_per_1m": 30.00,
            "cache_read_per_1m": 0.50,
            "cache_write_per_1m": 6.25,
        }
        stats = UsageStats(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
            model=model,
            has_token_usage=True,
        )
        # 5.00 + 30.00 + 0.50 + 6.25 standard <=272K rates.
        assert compute_cost(stats, pricing) == pytest.approx(41.75)
        assert estimate_list_cost(stats, pricing) == pytest.approx(41.75)

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("claude-opus-5-6", (4.00, 20.00, 0.20, 5.00)),
            ("claude-sonnet-5-6", (2.00, 10.00, 0.10, 2.50)),
            ("gpt-6.3-astra", (8.00, 40.00, 0.40, 10.00)),
            ("gemini-helium", (1.50, 7.50, 0.075, 0.0)),
            ("kimi-k3.2-flash", (0.30, 1.20, 0.006, 0.30)),
        ],
    )
    def test_december_2026_models_store_verified_rates(
        self, model: str, expected: tuple[float, float, float, float]
    ) -> None:
        rates = load_pricing()[model]["actual_price"]
        assert (
            rates["input_per_1m"],
            rates["output_per_1m"],
            rates["cache_read_per_1m"],
            rates["cache_write_per_1m"],
        ) == expected

    def test_gemini_neon_usage_has_a_standard_api_cost_estimate(self) -> None:
        [stats] = extract_gemini_usage(
            {
                "models": {
                    "gemini-4-neon": {
                        "input_tokens": 200_000,
                        "output_tokens": 10_000,
                        "cached": 100_000,
                    },
                },
            }
        )

        # 100K uncached input at $3, 10K output at $15, and 100K cached input at $0.15.
        assert estimate_list_cost(stats) == pytest.approx(0.465)

    def test_haiku_5_5_stores_the_base_prompt_tier(self) -> None:
        """The single rate card is the <=100K-prompt tier, the published base rate."""
        rates = load_pricing()["claude-haiku-5-5"]["actual_price"]
        assert rates == {
            "input_per_1m": 0.10,
            "output_per_1m": 0.50,
            "cache_read_per_1m": 0.01,
            "cache_write_per_1m": 0.125,
        }

    def test_deepseek_direct_rows_store_the_peak_rate(self) -> None:
        """DeepSeek off-peak is half of peak; the table stores the peak upper bound."""
        pricing = load_pricing()
        pro = pricing["deepseek-v4-pro"]
        assert pro["actual_price"]["input_per_1m"] == 1.32
        assert pro["actual_price"]["output_per_1m"] == 3.96
        assert "list_price" not in pro

    def test_markdown_comparison_table_matches_frontmatter_exactly(self) -> None:
        content, meta = fmf_read(_PRICING_DOC_PATH)
        assert meta is not None

        actual_rows = _parse_comparison_table(content)
        expected_rows = _build_expected_comparison_rows(meta)

        assert len(actual_rows) == len(expected_rows)
        for actual_row, expected_row in zip(actual_rows, expected_rows, strict=True):
            assert actual_row["model"] == expected_row["model"]
            assert actual_row["provider"] == expected_row["provider"]
            assert actual_row["input"] == expected_row["input"]
            assert actual_row["output"] == expected_row["output"]
            assert actual_row["cache_read"] == expected_row["cache_read"]
            assert actual_row["cache_write"] == expected_row["cache_write"]
            _, source_url = _parse_markdown_link(actual_row["source"])
            assert source_url == expected_row["source"]

    def test_frontmatter_models_are_either_documented_or_explicitly_omitted(self) -> None:
        content, meta = fmf_read(_PRICING_DOC_PATH)
        assert meta is not None
        documented_models = {row["model"] for row in _parse_comparison_table(content)}

        expected_models = set()
        for provider_data in meta["providers"].values():
            for model_name in provider_data["models"]:
                if model_name in _TABLE_OMITTED_MODELS:
                    continue
                expected_models.add(_MODEL_DISPLAY_NAMES.get(model_name, model_name))

        assert documented_models == expected_models

    def test_last_updated_is_not_older_than_any_last_reviewed(self) -> None:
        _, meta = fmf_read(_PRICING_DOC_PATH)
        assert meta is not None

        last_updated = date.fromisoformat(meta["last_updated"])
        model_review_dates = [
            date.fromisoformat(model_data["last_reviewed"])
            for provider_data in meta["providers"].values()
            for model_data in provider_data["models"].values()
        ]

        assert last_updated >= max(model_review_dates)


# ── Pi CLI usage extraction ─────────────────────────────────────


class TestSumPiUsage:
    def test_basic_extraction(self) -> None:
        agent_end = {
            "type": "agent_end",
            "messages": [
                {"role": "user", "content": "hello"},
                {
                    "role": "assistant",
                    "model": "claude-opus-4-6",
                    "provider": "anthropic",
                    "usage": {
                        "input": 3103,
                        "output": 96,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "totalTokens": 3199,
                        "cost": {"total": 0.017915},
                    },
                },
                {"role": "user", "content": "thanks"},
                {
                    "role": "assistant",
                    "model": "claude-opus-4-6",
                    "provider": "anthropic",
                    "usage": {
                        "input": 1,
                        "output": 287,
                        "cacheRead": 0,
                        "cacheWrite": 5676,
                        "totalTokens": 5964,
                        "cost": {"total": 0.042655},
                    },
                },
            ],
        }
        stats = sum_pi_usage(agent_end)
        assert stats.input_tokens == 3104
        assert stats.output_tokens == 383
        assert stats.cache_write_tokens == 5676
        assert abs(stats.cost_usd - 0.06057) < 0.001
        assert stats.model == "claude-opus-4-6"
        assert stats.provider == "anthropic"
        assert stats.cost_is_estimated is True

    @pytest.mark.parametrize(
        ("provider", "model", "reported_cost", "has_cost", "expected"),
        [
            ("vertex-maas", "deepseek-ai/deepseek-v4.1-flash-1017-maas", 0.0, False, 0.0546),
            ("vertex-maas", "deepseek-v4.1-flash-1017-maas", 0.0, False, 0.0546),
            ("vertex-maas", "deepseek-ai/deepseek-v4.1-flash-1017-maas", 0.25, True, 0.25),
            ("vertex-maas", "deepseek-ai/deepseek-v4.1-flash-maas", 0.0, True, 0.0),
            ("operator", "deepseek-ai/deepseek-v4.1-flash-1017-maas", 0.0, True, 0.0),
        ],
    )
    def test_reported_pi_cost_requires_a_price_basis(
        self, provider: str, model: str, reported_cost: float, has_cost: bool, expected: float
    ) -> None:
        stats = sum_pi_usage(
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "provider": provider,
                        "model": model,
                        "usage": {
                            "input": 100_000,
                            "output": 20_000,
                            "cacheRead": 100_000,
                            "cost": {"total": reported_cost},
                        },
                    },
                ],
            }
        )

        assert stats.has_token_usage
        assert stats.has_cost is has_cost
        assert estimate_list_cost(stats) == pytest.approx(expected)


# ── Claude Code usage extraction ───────────────────────────────


class TestSumClaudeUsage:
    def test_model_usage_is_the_whole_attempt_including_nested_models(self) -> None:
        result = {
            "type": "result",
            "total_cost_usd": 1.25,
            "num_turns": 4,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 20,
                "cache_read_input_tokens": 30,
                "cache_creation_input_tokens": 40,
            },
            "modelUsage": {
                "claude-opus": {
                    "inputTokens": 10,
                    "outputTokens": 20,
                    "cacheReadInputTokens": 30,
                    "cacheCreationInputTokens": 40,
                    "costUSD": 1.0,
                },
                "claude-haiku": {
                    "inputTokens": 5,
                    "outputTokens": 7,
                    "cacheReadInputTokens": 11,
                    "cacheCreationInputTokens": 13,
                    "costUSD": 0.25,
                },
            },
        }

        stats = sum_claude_usage(result, fallback_model="claude-opus")

        assert stats.input_tokens == 15
        assert stats.output_tokens == 27
        assert stats.cache_read_tokens == 41
        assert stats.cache_write_tokens == 53
        assert stats.cost_usd == pytest.approx(1.25)
        assert stats.model == "claude-opus"
        assert stats.provider == "anthropic"
        assert stats.cost_is_estimated is True

    def test_falls_back_to_top_level_usage_when_model_usage_is_absent(self) -> None:
        stats = sum_claude_usage(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 2,
                    "output_tokens": 3,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
            fallback_model="claude-sonnet",
        )

        assert stats.input_tokens == 2
        assert stats.output_tokens == 3
        assert stats.cache_read_tokens == 0
        assert stats.model == "claude-sonnet"

    def test_empty_messages(self) -> None:
        stats = sum_pi_usage({"type": "agent_end", "messages": []})
        assert stats.input_tokens == 0
        assert stats.cost_usd == 0.0

    def test_no_messages_key(self) -> None:
        stats = sum_pi_usage({"type": "agent_end"})
        assert stats.input_tokens == 0


# ── Gemini CLI usage extraction ─────────────────────────────────


class TestExtractGeminiUsage:
    def test_per_model_breakdown(self) -> None:
        stats_dict = {
            "total_tokens": 1274460,
            "input_tokens": 1244336,
            "output_tokens": 19105,
            "cached": 1055731,
            "tool_calls": 33,
            "models": {
                "gemini-3.1-pro-preview-customtools": {
                    "total_tokens": 1238040,
                    "input_tokens": 1208999,
                    "output_tokens": 18751,
                    "cached": 1055731,
                },
                "gemini-3-flash-preview": {
                    "total_tokens": 36420,
                    "input_tokens": 35337,
                    "output_tokens": 354,
                    "cached": 0,
                },
            },
        }
        result = extract_gemini_usage(stats_dict)
        assert len(result) == 2
        pro = next(r for r in result if r.model == "gemini-3.1-pro-preview-customtools")
        assert pro.input_tokens == 153268
        assert pro.output_tokens == 29041
        assert pro.cache_read_tokens == 1055731
        assert pro.provider == "google"

    def test_aggregate_fallback(self) -> None:
        stats_dict = {
            "input_tokens": 5000,
            "output_tokens": 1000,
            "cached": 200,
            "tool_calls": 5,
        }
        result = extract_gemini_usage(stats_dict)
        assert len(result) == 1
        assert result[0].input_tokens == 4800
        assert result[0].cache_read_tokens == 200
        assert result[0].tool_calls == 5

    def test_billed_output_recovers_reasoning_from_the_total(self) -> None:
        """Gemini's reported output excludes reasoning; billed output must include it.

        Numbers are one model entry from ``tests/fixtures/trace_agents/gemini-sample.jsonl``.
        """
        stats_dict = {
            "input_tokens": 1_625_601,
            "output_tokens": 9_429,
            "cached": 960_013,
            "total_tokens": 1_650_379,
        }
        billed = extract_gemini_usage(stats_dict)[0].output_tokens
        assert billed == 24_778
        assert billed == stats_dict["total_tokens"] - stats_dict["input_tokens"]

    @pytest.mark.parametrize("per_model", [False, True], ids=["aggregate", "per-model"])
    @pytest.mark.parametrize(
        ("input_fields", "expected_input", "expected_output"),
        [
            pytest.param({}, 0, 9_429, id="missing"),
            pytest.param({"input_tokens": None}, 0, 9_429, id="null"),
            pytest.param({"input_tokens": False}, 0, 9_429, id="false"),
            pytest.param({"input_tokens": True}, 0, 9_429, id="true"),
            pytest.param({"input_tokens": ""}, 0, 9_429, id="empty-string"),
            pytest.param({"input_tokens": "0"}, 0, 9_429, id="numeric-string"),
            pytest.param({"input_tokens": -1}, 0, 9_429, id="negative"),
            pytest.param({"input_tokens": -0.5}, 0, 9_429, id="negative-fraction"),
            pytest.param({"input_tokens": float("nan")}, 0, 9_429, id="nan"),
            pytest.param({"input_tokens": float("inf")}, 0, 9_429, id="infinity"),
            pytest.param({"input_tokens": float("-inf")}, 0, 9_429, id="negative-infinity"),
            pytest.param({"input_tokens": []}, 0, 9_429, id="array"),
            pytest.param({"input_tokens": 0}, 0, 1_650_379, id="measured-zero"),
            pytest.param({"input_tokens": 0.0}, 0, 1_650_379, id="measured-float-zero"),
            pytest.param({"input_tokens": 1_625_601}, 1_625_601, 24_778, id="measured"),
            pytest.param({"input_tokens": 10**400}, 10**400, 9_429, id="large-integer"),
        ],
    )
    def test_residual_requires_valid_input_evidence(
        self,
        per_model: bool,
        input_fields: dict[str, object],
        expected_input: int,
        expected_output: int,
    ) -> None:
        """Invalid or absent input cannot justify treating the total as output."""
        stats_dict = {"output_tokens": 9_429, "total_tokens": 1_650_379, **input_fields}
        payload = {"models": {"gemini-test": stats_dict}} if per_model else stats_dict
        stats = extract_gemini_usage(payload)[0]
        assert stats.input_tokens == expected_input
        assert stats.output_tokens == expected_output

    @pytest.mark.parametrize("per_model", [False, True], ids=["aggregate", "per-model"])
    @pytest.mark.parametrize(
        "total_fields",
        [
            pytest.param({}, id="missing"),
            pytest.param({"total_tokens": None}, id="null"),
            pytest.param({"total_tokens": False}, id="false"),
            pytest.param({"total_tokens": ""}, id="empty-string"),
            pytest.param({"total_tokens": -1}, id="negative"),
            pytest.param({"total_tokens": float("nan")}, id="nan"),
            pytest.param({"total_tokens": float("inf")}, id="infinity"),
            pytest.param({"total_tokens": float("-inf")}, id="negative-infinity"),
        ],
    )
    def test_invalid_total_falls_back_to_reported_output(
        self, per_model: bool, total_fields: dict[str, object]
    ) -> None:
        stats_dict = {"input_tokens": 1_625_601, "output_tokens": 9_429, **total_fields}
        payload = {"models": {"gemini-test": stats_dict}} if per_model else stats_dict
        assert extract_gemini_usage(payload)[0].output_tokens == 9_429

    def test_reported_output_is_the_floor(self) -> None:
        """A stats block with no total falls back to the reported field."""
        stats_dict = {"input_tokens": 5_000, "output_tokens": 1_000, "cached": 200}
        assert extract_gemini_usage(stats_dict)[0].output_tokens == 1_000


# ── Codex CLI usage extraction ──────────────────────────────────


class TestSumCodexUsage:
    """codex-cli 0.124.0 turn.completed envelope — usage inline."""

    def test_extracts_inline_usage(self) -> None:
        event = {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 6740,
                "cached_input_tokens": 1024,
                "output_tokens": 123,
            },
        }
        stats = sum_codex_usage(event)
        assert stats.input_tokens == 5716
        assert stats.cache_read_tokens == 1024
        assert stats.output_tokens == 123
        assert stats.provider == "openai"

    def test_missing_usage_returns_zeros(self) -> None:
        stats = sum_codex_usage({"type": "turn.completed"})
        assert stats.input_tokens == 0
        assert stats.output_tokens == 0
        assert stats.cache_read_tokens == 0
        assert stats.provider == "openai"

    @pytest.mark.parametrize(
        ("reported_reads", "reads", "writes", "cost"),
        [(8, 8, 2, 0.0000158), (12, 10, 0, 0.000011)],
    )
    def test_codex_caps_cache_buckets_at_reported_input(
        self, reported_reads: int, reads: int, writes: int, cost: float
    ) -> None:
        stats = sum_codex_usage(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 10,
                    "cached_input_tokens": reported_reads,
                    "cache_write_input_tokens": 8,
                    "output_tokens": 1,
                },
            }
        )
        stats.model = "gpt-6.1-sol"

        assert (stats.input_tokens, stats.cache_read_tokens, stats.cache_write_tokens) == (
            0,
            reads,
            writes,
        )
        assert stats.total_tokens == 11
        assert estimate_list_cost(stats) == pytest.approx(cost)

    def test_usage_cost_roll_up(self) -> None:
        """End-to-end: codex usage + pricing.md rates produce expected cost."""
        event = {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 1_000_000,  # 1M input tokens
                "cached_input_tokens": 0,
                "output_tokens": 1_000_000,  # 1M output tokens
            },
        }
        stats = sum_codex_usage(event)
        stats.model = "gpt-5.5"
        pricing = load_pricing()
        cost = compute_cost(stats, pricing)
        # gpt-5.5: $5.00 input / $30.00 output per 1M. Expect $35.00.
        assert cost == pytest.approx(35.00, abs=0.01)


# ── The shared token basis ──────────────────────────────────────


class TestBilledOutputIsOneDefinition:
    """Complete usage evidence reaches one output basis in all four adapters.

    The same turn, described in each provider's own vocabulary: 9,429 visible
    output tokens plus 15,349 reasoning tokens against 1,625,601 input. Anthropic
    and OpenAI count reasoning in the output field they report; Gemini does not
    and reports it only inside its total. Pi carries the provider's normalized
    output. All four must land on 24,778; partial-record fallbacks are tested
    separately because they cannot guarantee reasoning-inclusive output.
    """

    _VISIBLE_OUTPUT = 9_429
    _BILLED_OUTPUT = 24_778
    _INPUT = 1_625_601
    _CACHE_READ = 300
    _CACHE_WRITE = 400

    def test_gemini_reconstructs_it(self) -> None:
        stats = extract_gemini_usage(
            {
                "input_tokens": self._INPUT,
                "output_tokens": self._VISIBLE_OUTPUT,
                "cached": 0,
                "total_tokens": self._INPUT + self._BILLED_OUTPUT,
            }
        )[0]
        assert stats.output_tokens == self._BILLED_OUTPUT

    def test_claude_reports_it_directly(self) -> None:
        stats = sum_claude_usage(
            {
                "modelUsage": {
                    "claude-opus-5": {
                        "inputTokens": self._INPUT,
                        "outputTokens": self._BILLED_OUTPUT,
                        "cacheReadInputTokens": self._CACHE_READ,
                        "cacheCreationInputTokens": self._CACHE_WRITE,
                    }
                }
            }
        )
        assert stats.output_tokens == self._BILLED_OUTPUT
        assert stats.total_tokens == (
            self._INPUT + self._BILLED_OUTPUT + self._CACHE_READ + self._CACHE_WRITE
        )

    def test_pi_preserves_provider_output_and_cache_writes(self) -> None:
        stats = sum_pi_usage(
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "claude-opus-5",
                        "provider": "anthropic",
                        "usage": {
                            "input": self._INPUT,
                            "output": self._BILLED_OUTPUT,
                            "cacheRead": self._CACHE_READ,
                            "cacheWrite": self._CACHE_WRITE,
                        },
                    }
                ],
            }
        )
        assert stats.output_tokens == self._BILLED_OUTPUT
        assert stats.cache_write_tokens == self._CACHE_WRITE
        assert stats.total_tokens == (
            self._INPUT + self._BILLED_OUTPUT + self._CACHE_READ + self._CACHE_WRITE
        )

    def test_codex_reports_it_directly(self) -> None:
        stats = sum_codex_usage(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": self._INPUT,
                    "cached_input_tokens": 0,
                    "output_tokens": self._BILLED_OUTPUT,
                },
            }
        )
        assert stats.output_tokens == self._BILLED_OUTPUT


# ── LogFile.usage_stats integration ─────────────────────────────


class TestLogFileUsageStats:
    def test_pi_logfile_populates_usage_stats(self, tmp_path: Path) -> None:
        log_path = tmp_path / "step_ctx.jsonl"
        lines = [
            json.dumps({"type": "session", "version": 3, "id": "test", "cwd": "/tmp"}),
            json.dumps({"type": "agent_start", "model": "claude-opus-4-6"}),
            json.dumps(
                {
                    "type": "agent_end",
                    "messages": [
                        {"role": "user", "content": "hi"},
                        {
                            "role": "assistant",
                            "model": "claude-opus-4-6",
                            "provider": "anthropic",
                            "usage": {
                                "input": 100,
                                "output": 50,
                                "cacheRead": 200,
                                "cacheWrite": 10,
                                "cost": {"total": 0.05},
                            },
                        },
                    ],
                }
            ),
        ]
        log_path.write_text("\n".join(lines) + "\n")

        lf = LogFile(log_path, 0)
        lf.read_new_events()

        assert lf.usage_stats is not None
        assert lf.usage_stats.input_tokens == 100
        assert lf.usage_stats.output_tokens == 50
        assert lf.usage_stats.cache_read_tokens == 200
        assert lf.usage_stats.cache_write_tokens == 10
        assert abs(lf.usage_stats.cost_usd - 0.05) < 0.001
        assert lf.usage_stats.model == "claude-opus-4-6"
        assert lf.usage_stats.steps == 1

    def test_claude_logfile_populates_usage_stats(self, tmp_path: Path) -> None:
        log_path = tmp_path / "step_ctx.jsonl"
        lines = [
            json.dumps(
                {
                    "type": "system",
                    "subtype": "init",
                    "model": "claude-sonnet-4-6",
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "is_error": False,
                    "cost_usd": 0.045,
                    "duration_ms": 5000,
                    "usage": {
                        "input_tokens": 5000,
                        "output_tokens": 300,
                        "cache_read_input_tokens": 60000,
                        "cache_creation_input_tokens": 1000,
                    },
                }
            ),
        ]
        log_path.write_text("\n".join(lines) + "\n")

        lf = LogFile(log_path, 0)
        lf.read_new_events()

        assert lf.usage_stats is not None
        assert lf.usage_stats.input_tokens == 5000
        assert lf.usage_stats.output_tokens == 300
        assert lf.usage_stats.cache_read_tokens == 60000
        assert lf.usage_stats.cache_write_tokens == 1000
        assert abs(lf.usage_stats.cost_usd - 0.045) < 0.001
        assert lf.usage_stats.provider == "anthropic"
        assert lf.usage_stats.steps == 1

    def test_gemini_logfile_populates_usage_stats(self, tmp_path: Path) -> None:
        log_path = tmp_path / "step_ctx.jsonl"
        lines = [
            "YOLO mode enabled",
            json.dumps(
                {
                    "type": "result",
                    "status": "success",
                    "stats": {
                        "input_tokens": 10000,
                        "output_tokens": 500,
                        "cached": 8000,
                        "duration_ms": 30000,
                        "tool_calls": 5,
                        "models": {
                            "gemini-3.1-pro-preview-customtools": {
                                "input_tokens": 10000,
                                "output_tokens": 500,
                                "cached": 8000,
                            },
                        },
                    },
                }
            ),
        ]
        log_path.write_text("\n".join(lines) + "\n")

        lf = LogFile(log_path, 0)
        lf.read_new_events()

        assert lf.usage_stats is not None
        assert lf.usage_stats.input_tokens == 2000
        assert lf.usage_stats.output_tokens == 500
        assert lf.usage_stats.cache_read_tokens == 8000
        assert lf.usage_stats.cost_is_estimated is True
        assert lf.usage_stats.steps == 1


# ── Aggregation ─────────────────────────────────────────────────


def _make_pi_log(tmp_path: Path, variant: str, filename: str, agent_end: dict[str, Any]) -> LogFile:
    """Helper to create a Pi CLI log file and parse it."""
    variant_dir = tmp_path / variant / ".logs"
    variant_dir.mkdir(parents=True, exist_ok=True)
    log_path = variant_dir / filename
    lines = [
        json.dumps({"type": "session", "version": 3, "id": "test", "cwd": "/tmp"}),
        json.dumps({"type": "agent_start", "model": "claude-opus-4-6"}),
        json.dumps(agent_end),
    ]
    log_path.write_text("\n".join(lines) + "\n")
    lf = LogFile(log_path, 0)
    lf.read_new_events()
    return lf


class _SyntheticToolProfileSource:
    name = "synthetic"

    def matches(self, path: Path) -> bool:
        return path.name == "tool-events.jsonl"

    def aggregate(
        self,
        paths: Sequence[Path],
        *,
        variant_fn: Callable[[Path], str],
    ) -> dict[str, ToolRunProfile]:
        variant = variant_fn(paths[0])
        return {
            variant: ToolRunProfile(
                variant=variant,
                records=1,
                per_tool={
                    "lookup": ToolCallStats(
                        tool_name="lookup",
                        calls=4,
                        ok=3,
                        failures={"tool_error": 1},
                        duration_s=4.0,
                    )
                },
                total_configs=1,
                cutoff_disc_pct=0.0,
            )
        }


class TestAggregateUsage:
    def test_aggregates_across_variants(self, tmp_path: Path) -> None:
        lf1 = _make_pi_log(
            tmp_path,
            "pi-cli-opus",
            "step_t1.jsonl",
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "claude-opus-4-6",
                        "provider": "anthropic",
                        "usage": {
                            "input": 1000,
                            "output": 100,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "cost": {"total": 0.05},
                        },
                    }
                ],
            },
        )
        lf2 = _make_pi_log(
            tmp_path,
            "pi-cli-opus",
            "step_t2.jsonl",
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "claude-opus-4-6",
                        "provider": "anthropic",
                        "usage": {
                            "input": 2000,
                            "output": 200,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "cost": {"total": 0.10},
                        },
                    }
                ],
            },
        )

        report = aggregate_usage([lf1, lf2])

        assert report.totals.input_tokens == 3000
        assert report.totals.output_tokens == 300
        assert report.totals.cost.actual.cost_usd is None
        assert report.totals.cost.list.cost_usd is not None
        assert abs(report.totals.cost.list.cost_usd - 0.15) < 0.001
        assert "pi-cli-opus" in report.by_variant
        assert "claude-opus-4-6" in report.by_model
        assert "anthropic" in report.by_provider

    def test_unknown_model_warning(self, tmp_path: Path) -> None:
        lf = _make_pi_log(
            tmp_path,
            "pi-unknown",
            "step_t1.jsonl",
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "unknown-model-xyz",
                        "provider": "unknown",
                        "usage": {
                            "input": 100,
                            "output": 10,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "cost": {"total": 0.0},
                        },
                    }
                ],
            },
        )

        report = aggregate_usage([lf])
        assert report.totals.cost.actual.cost_usd is None
        assert report.totals.cost.list.cost_usd == 0
        assert not report.warnings

    def test_explicit_cli_zero_remains_list_estimate_zero(self, tmp_path: Path) -> None:
        """A CLI-supplied zero is evidence and must not trigger price-table replacement."""
        lf = _make_pi_log(
            tmp_path,
            "pi-cli-deepseek",
            "step_t1.jsonl",
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "deepseek-ai/deepseek-v3.2-maas",
                        "provider": "",
                        "usage": {
                            "input": 1_000_000,
                            "output": 100_000,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "cost": {"total": 0.0},
                        },
                    }
                ],
            },
        )

        report = aggregate_usage([lf])

        assert report.totals.cost.actual.cost_usd is None
        assert report.totals.cost.list.cost_usd == 0
        assert report.totals.cost.list.is_estimated is True

        # Data appears at every aggregation level.
        assert "pi-cli-deepseek" in report.by_variant
        assert "deepseek-ai/deepseek-v3.2-maas" in report.by_model
        assert "vertex-maas" in report.by_provider


# ── Report writing ──────────────────────────────────────────────


class TestWriteUsageReport:
    def test_writes_valid_frontmatter(self, tmp_path: Path) -> None:
        lf = _make_pi_log(
            tmp_path,
            "pi-cli-opus",
            "step_t1.jsonl",
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "claude-opus-4-6",
                        "provider": "anthropic",
                        "usage": {
                            "input": 5000,
                            "output": 500,
                            "cacheRead": 1000,
                            "cacheWrite": 0,
                            "cost": {"total": 0.12},
                        },
                    }
                ],
            },
        )

        out = tmp_path / "usage.md"
        write_usage_report(out, "test-run", "predict", [lf])

        assert out.exists()
        content, meta = fmf_read(out)
        assert meta is not None
        assert meta["run_id"] == "test-run"
        assert meta["phase"] == "predict"
        assert "totals" in meta
        assert meta["totals"]["input_tokens"] == 5000
        assert meta["totals"]["cost"].get("actual", {}).get("cost_usd") is None
        assert meta["totals"]["cost"]["list"]["cost_usd"] == 0.12
        assert "# Usage Report" in content
        assert "Actual Cost" in content
        assert "List Cost" in content

    def test_report_keeps_actual_unmeasured_and_explicit_list_zero(self, tmp_path: Path) -> None:
        """Human output distinguishes absent billing from an explicit CLI zero."""
        lf = _make_pi_log(
            tmp_path,
            "pi-cli-deepseek",
            "step_t1.jsonl",
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "deepseek-ai/deepseek-v3.2-maas",
                        "provider": "",
                        "usage": {
                            "input": 1_000_000,
                            "output": 100_000,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "cost": {"total": 0.0},
                        },
                    }
                ],
            },
        )

        out = tmp_path / "usage.md"
        write_usage_report(out, "test-run", "predict", [lf])

        content, meta = fmf_read(out)
        assert meta is not None
        actual_cost = meta["totals"]["cost"].get("actual", {}).get("cost_usd")
        list_cost = meta["totals"]["cost"]["list"]["cost_usd"]
        assert actual_cost is None
        assert list_cost == 0
        assert "Total actual cost: **unmeasured**" in content
        assert "Total list cost: **$0.00**" in content

    def test_writes_profiles_from_registered_tool_event_source(self, tmp_path: Path) -> None:
        lf = _make_pi_log(
            tmp_path,
            "synthetic",
            "step_t1.jsonl",
            {
                "type": "agent_end",
                "messages": [
                    {
                        "role": "assistant",
                        "model": "claude-opus-4-6",
                        "provider": "anthropic",
                        "usage": {"input": 1000, "output": 100, "cost": {"total": 0.01}},
                    }
                ],
            },
        )

        session_dir = tmp_path / "synthetic"
        session_dir.mkdir(parents=True, exist_ok=True)
        events_path = session_dir / "tool-events.jsonl"
        events_path.write_text("{}\n")

        out = tmp_path / "usage.md"
        registry = get_plugin_registry()
        original_sources = registry.tool_profile_sources.copy()
        try:
            registry.register_tool_profile_source(_SyntheticToolProfileSource())
            write_usage_report(
                out,
                "test-run",
                "phase",
                [lf],
                tool_event_files=[events_path],
                phase_dir=tmp_path,
            )
        finally:
            registry.tool_profile_sources = original_sources

        content, meta = fmf_read(out)
        assert meta is not None
        profiles = meta["tool_profiles"]
        assert "synthetic" in profiles
        profile = profiles["synthetic"]
        assert profile["records"] == 1
        assert profile["total_configs"] == 1
        assert profile["per_tool"]["lookup"]["calls"] == 4
        assert profile["per_tool"]["lookup"]["ok"] == 3
        assert profile["per_tool"]["lookup"]["failures"] == {"tool_error": 1}
        assert "## Tool-use by Variant" in content
        assert "| Variant | Records | Tool calls | Tool fail%" in content
        assert "| synthetic | 1 | 4 | 25.0% | 0.0% | off | 0.00 |" in content

    def test_rate_limit_events_bin_by_provider_adapter_variant(self, tmp_path: Path) -> None:
        # Claude-code log with one blocked + one allowed rate_limit_event.
        log_path = tmp_path / "pi-cli-opus" / ".logs" / "step_t1.jsonl"
        log_path.parent.mkdir(parents=True)
        log_path.write_text(
            json.dumps({"type": "system", "subtype": "init", "session_id": "s", "model": "opus"})
            + "\n"
            + json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {"status": "blocked", "rateLimitType": "five_hour"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {"status": "blocked", "rateLimitType": "five_hour"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"},
                }
            )
            + "\n"
        )
        lf = LogFile(log_path, 0)
        lf.read_new_events()
        report = aggregate_usage([lf], pricing={})
        assert len(report.rate_limit_stats) == 1
        rls = report.rate_limit_stats[0]
        assert rls.provider == "anthropic"
        assert rls.adapter == "claude"
        assert rls.variant == "pi-cli-opus"
        assert rls.count == 2  # allowed excluded

    def test_tool_event_files_without_phase_dir_raises(self, tmp_path: Path) -> None:
        lf = _make_pi_log(
            tmp_path,
            "v",
            "s.jsonl",
            {"type": "agent_end", "messages": []},
        )
        session_dir = tmp_path / "v" / "e" / ".logs"
        session_dir.mkdir(parents=True)
        (session_dir / "resource-events.jsonl").write_text("")

        with pytest.raises(ValueError, match="phase_dir"):
            write_usage_report(
                tmp_path / "usage.md",
                "r",
                "p",
                [lf],
                tool_event_files=[session_dir / "resource-events.jsonl"],
            )


# ── Usage model tests ────────────────────────────────────────────


from metaproc.models.usage import (
    CostPair,
    CostView,
    ProviderRateLimitStats,
    ToolCallStats,
    ToolRunProfile,
    UsageBucket,
    UsageReport,
    bucket_to_dict,
    usage_report_to_frontmatter,
)


class TestUsageModels:
    def test_cost_view_defaults(self) -> None:
        cv = CostView()
        assert cv.cost_usd is None
        assert cv.is_estimated is False

    def test_cost_pair_defaults(self) -> None:
        cp = CostPair()
        assert cp.actual.cost_usd is None
        assert cp.list.cost_usd is None

    def test_bucket_to_dict_omits_zeros(self) -> None:
        bucket = UsageBucket(
            input_tokens=1000,
            steps=3,
            model="test-model",
            cost=CostPair(
                actual=CostView(cost_usd=1.5),
                list=CostView(cost_usd=2.0, is_estimated=True),
            ),
        )
        d = bucket_to_dict(bucket)
        assert d["input_tokens"] == 1000
        assert "output_tokens" not in d
        assert "cache_read_tokens" not in d
        assert "duration_s" not in d
        cost = d["cost"]
        assert isinstance(cost, dict)
        assert cost["actual"] == {"cost_usd": 1.5}
        assert cost["list"] == {"cost_usd": 2.0, "is_estimated": True}

    def test_bucket_to_dict_excludes_timing_when_requested(self) -> None:
        bucket = UsageBucket(duration_s=100.0, tool_calls=5, steps=1)
        d = bucket_to_dict(bucket, include_timing=False)
        assert "duration_s" not in d
        assert "tool_calls" not in d

    def test_cost_usd_rounds_to_3_decimals(self) -> None:
        cv = CostView(cost_usd=1.23456789)

        d = _cost_view_dict(cv)
        assert d["cost_usd"] == 1.235

    def test_usage_report_round_trip(self) -> None:
        report = UsageReport(
            run_id="test-run",
            phase="predict",
            generated="2026-01-01T00:00:00Z",
            totals=UsageBucket(
                input_tokens=1000,
                output_tokens=500,
                steps=2,
                cost=CostPair(
                    actual=CostView(cost_usd=1.5),
                    list=CostView(cost_usd=2.0, is_estimated=True),
                ),
            ),
            by_variant={"v1": UsageBucket(steps=1)},
            warnings=["test warning"],
        )
        fm = usage_report_to_frontmatter(report)
        parsed = UsageReport.model_validate(fm)
        assert parsed.run_id == "test-run"
        assert parsed.totals.input_tokens == 1000
        # cost_usd round-trips through 3-decimal rounding.
        assert parsed.totals.cost.actual.cost_usd == 1.5
        assert parsed.totals.cost.list.is_estimated is True
        assert "v1" in parsed.by_variant
        assert parsed.warnings == ["test warning"]


class TestToolUseModels:
    """New models for tool-use telemetry (plan spec tool4)."""

    def test_tool_call_stats_defaults(self) -> None:
        stats = ToolCallStats(tool_name="filtered_web_search")
        assert stats.tool_name == "filtered_web_search"
        assert stats.calls == 0
        assert stats.ok == 0
        assert stats.failures == {}
        assert stats.duration_s == 0.0

    def test_tool_call_stats_accepts_failure_kinds(self) -> None:
        stats = ToolCallStats(
            tool_name="prices_historical",
            calls=10,
            ok=8,
            failures={"tool_error": 1, "tool_timeout": 1},
            duration_s=123.4,
        )
        assert stats.calls == 10
        assert stats.ok + sum(stats.failures.values()) == stats.calls

    def test_tool_run_profile_defaults(self) -> None:
        profile = ToolRunProfile(variant="pi-glm-5", records=0)
        assert profile.variant == "pi-glm-5"
        assert profile.records == 0
        assert profile.per_tool == {}
        assert profile.cutoff_disc_pct is None
        assert profile.live_mode_configs == 0
        assert profile.total_configs == 0

    def test_tool_run_profile_with_per_tool(self) -> None:
        profile = ToolRunProfile(
            variant="pi-deepseek-v3.2",
            records=15,
            per_tool={
                "research_reports": ToolCallStats(tool_name="research_reports", calls=30, ok=30)
            },
            total_configs=15,
            live_mode_configs=0,
            cutoff_disc_pct=100.0,
        )
        assert profile.per_tool["research_reports"].calls == 30
        assert profile.cutoff_disc_pct == 100.0

    def test_provider_rate_limit_stats_defaults(self) -> None:
        prls = ProviderRateLimitStats(provider="vertex-maas", adapter="pi", variant="pi-glm-5")
        assert prls.provider == "vertex-maas"
        assert prls.adapter == "pi"
        assert prls.variant == "pi-glm-5"
        assert prls.count == 0

    def test_usage_report_round_trip_with_tool_profiles(self) -> None:
        report = UsageReport(
            run_id="test-run",
            phase="mine",
            generated="2026-04-20T00:00:00Z",
            tool_profiles={
                "pi-glm-5": ToolRunProfile(
                    variant="pi-glm-5",
                    records=2,
                    per_tool={
                        "filtered_web_search": ToolCallStats(
                            tool_name="filtered_web_search",
                            calls=4,
                            ok=3,
                            failures={"tool_error": 1},
                            duration_s=200.0,
                        ),
                    },
                    total_configs=2,
                    live_mode_configs=0,
                    cutoff_disc_pct=100.0,
                )
            },
            rate_limit_stats=[
                ProviderRateLimitStats(
                    provider="vertex-maas", adapter="pi", variant="pi-glm-5", count=3
                ),
            ],
        )
        fm = usage_report_to_frontmatter(report)
        parsed = UsageReport.model_validate(fm)
        tp = parsed.tool_profiles["pi-glm-5"]
        assert tp.records == 2
        assert tp.per_tool["filtered_web_search"].calls == 4
        assert tp.per_tool["filtered_web_search"].failures == {"tool_error": 1}
        assert tp.cutoff_disc_pct == 100.0
        assert len(parsed.rate_limit_stats) == 1
        assert parsed.rate_limit_stats[0].count == 3

    def test_tool_run_profile_native_web_search_round_trip(self) -> None:
        report = UsageReport(
            run_id="r",
            phase="mine",
            generated="2026-04-20T00:00:00Z",
            tool_profiles={
                "pi-gemini-3.1-pro": ToolRunProfile(
                    variant="pi-gemini-3.1-pro",
                    records=3,
                    total_configs=3,
                    native_web_search_configs=3,
                ),
                "pi-glm-5": ToolRunProfile(
                    variant="pi-glm-5",
                    records=1,
                    total_configs=1,
                    native_web_search_configs=0,
                ),
            },
        )
        fm = usage_report_to_frontmatter(report)
        tool_profiles = cast(dict[str, dict[str, object]], fm["tool_profiles"])
        grounded = tool_profiles["pi-gemini-3.1-pro"]
        assert grounded["native_web_search_configs"] == 3
        # Zero value elided (matches live_mode_configs convention).
        plain = tool_profiles["pi-glm-5"]
        assert "native_web_search_configs" not in plain
        parsed = UsageReport.model_validate(fm)
        assert parsed.tool_profiles["pi-gemini-3.1-pro"].native_web_search_configs == 3
        assert parsed.tool_profiles["pi-glm-5"].native_web_search_configs == 0

    def test_usage_report_reads_without_tool_fields_backward_compatible(self) -> None:
        report = UsageReport(
            run_id="legacy-run",
            phase="predict",
            generated="2026-01-01T00:00:00Z",
        )
        fm = usage_report_to_frontmatter(report)
        parsed = UsageReport.model_validate(fm)
        assert parsed.tool_profiles == {}
        assert parsed.rate_limit_stats == []


class TestDualCostAccumModelAttribution:
    """Variant accumulators should attribute the dominant model, not first-seen."""

    def test_dominant_model_wins(self, tmp_path: Path) -> None:

        accum = _DualCostAccum()
        # First entry: small summary step with glm-5
        accum.add(
            UsageStats(input_tokens=100, output_tokens=50, model="glm-5", provider="vertex-maas"),
            actual=0.0,
            actual_estimated=True,
            list_=0.0,
            list_estimated=True,
        )
        # Second entry: large generation step with deepseek
        accum.add(
            UsageStats(
                input_tokens=5000, output_tokens=2000, model="deepseek-v3.2", provider="vertex-maas"
            ),
            actual=0.0,
            actual_estimated=True,
            list_=0.0,
            list_estimated=True,
        )
        bucket = accum.to_bucket()
        assert bucket.model == "deepseek-v3.2"
        assert bucket.provider == "vertex-maas"

    def test_single_model(self, tmp_path: Path) -> None:

        accum = _DualCostAccum()
        accum.add(
            UsageStats(
                input_tokens=1000, output_tokens=500, model="deepseek-v3.2", provider="vertex-maas"
            ),
            actual=0.0,
            actual_estimated=True,
            list_=0.0,
            list_estimated=True,
        )
        bucket = accum.to_bucket()
        assert bucket.model == "deepseek-v3.2"


class TestWriteUsageArenaToolsDiscovery:
    """Regression for the post-Arena-CLI-cutover write-usage discovery glob.

    The C1+C2 cutover (commit 351c4ea95) moved the Arena ResourceEvent JSONL
    file from per-ticker layout (`<variant>/<ticker>/.logs/tools/arena/...`)
    to a single phase-level flat file (`<phase>/.logs/tools/arena/...`).
    The write-usage CLI's default discovery glob was not updated, so it
    silently reported '0 with usage data' for every post-cutover run dir
    until the operator passed --arena-tools-glob explicitly. Surfaced
    a mid-resume validation pass.
    """

    def _write_event(self, events_path: Path) -> None:
        events_path.parent.mkdir(parents=True, exist_ok=True)
        events_path.write_text(
            json.dumps(
                {
                    "event": "tool_call",
                    "ts": "2026-05-21T08:00:00.000Z",
                    "hierarchy": {
                        "run_id": "test-run",
                        "step_node_id": "analysis-research",
                        "item_key": "AAA",
                        "tool_name": "company_fundamentals_bundle",
                    },
                    "metrics": {
                        "tool_calls": 1,
                        "tool_failures": 0,
                        "tool_exec_s": 3.0,
                    },
                    "taxonomy": {
                        "tool_path": [
                            "execution",
                            "tool",
                            "arena",
                            "bundle",
                            "company_fundamentals_bundle",
                        ],
                        "time_kind_path": ["time", "tool_exec"],
                        "policy_path": ["policy", "1"],
                        "extra_paths": {"mode": ["backtest"]},
                    },
                    "source": {
                        "kind": "arena_cli",
                        "path": str(events_path),
                    },
                    "failure_kind": None,
                }
            )
            + "\n",
            encoding="utf-8",
        )

    def test_native_agent_transcripts_are_not_parsed_as_captured_streams(
        self, tmp_path: Path
    ) -> None:
        phase_dir = tmp_path / "analysis-research"
        captured = phase_dir / ".logs" / "tasks" / "predict" / "AAA" / "captured.jsonl"
        native = (
            phase_dir
            / ".logs"
            / "native"
            / "predict"
            / "AAA"
            / "captured.codex-sessions"
            / "rollout.jsonl"
        )
        captured.parent.mkdir(parents=True)
        native.parent.mkdir(parents=True)
        captured.write_text("")
        native.write_text(json.dumps({"type": "session_meta", "id": "native"}) + "\n")

        result = CliRunner().invoke(app, ["write-usage", str(phase_dir)])

        assert result.exit_code == 0, result.output
        assert "Found 1 log files" in result.output

    def test_default_glob_finds_flat_phase_level_path(self, tmp_path: Path) -> None:
        """Post-cutover canonical layout: <phase>/.logs/tools/arena/resource-events.jsonl"""

        phase_dir = tmp_path / "analysis-research"
        phase_dir.mkdir()
        events_path = phase_dir / ".logs" / "tools" / "arena" / "resource-events.jsonl"
        self._write_event(events_path)
        # Also drop a non-arena .jsonl so write-usage doesn't bail early on
        # "No .jsonl files found".
        (phase_dir / "other.jsonl").write_text("")

        result = CliRunner().invoke(app, ["write-usage", str(phase_dir)])
        assert result.exit_code == 0, result.output
        assert "Found 1 external ResourceEvent sessions" in result.output, (
            "default glob must match the post-cutover flat path "
            f".logs/tools/arena/resource-events.jsonl. Output: {result.output}"
        )

    def test_default_glob_falls_back_to_legacy_per_ticker_layout(self, tmp_path: Path) -> None:
        """Pre-cutover backward-compat: per-ticker layout still discovered."""

        phase_dir = tmp_path / "analysis-research"
        phase_dir.mkdir()
        # Legacy per-ticker path: <variant>/<ticker>/.logs/tools/arena/...
        events_path = (
            phase_dir
            / "claude-opus"
            / "AAA"
            / ".logs"
            / "tools"
            / "arena"
            / "resource-events.jsonl"
        )
        self._write_event(events_path)
        (phase_dir / "other.jsonl").write_text("")

        result = CliRunner().invoke(app, ["write-usage", str(phase_dir)])
        assert result.exit_code == 0, result.output
        assert "Found 1 external ResourceEvent sessions" in result.output, (
            "default glob must fall back to the legacy per-ticker layout "
            f"when the flat path is absent. Output: {result.output}"
        )
