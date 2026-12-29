"""Browser lifecycle contract for asynchronous Metaproc views."""

from __future__ import annotations

import importlib.resources
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from metaproc.metabrowser_plugin import plugin_dir
from tests.plugin_manifest_contract import manifest_contracts_json

SHIM = Path(__file__).resolve().parent / "dom" / "test_metaproc_plugin_lifecycle.js"
METABROWSER_PACKAGE_ROOT = Path(str(importlib.resources.files("metabrowser")))
MANIFEST_CONTRACTS = manifest_contracts_json(
    METABROWSER_PACKAGE_ROOT,
    plugin_dir(),
)
NODE_SUBPROCESS_TIMEOUT_SECONDS = 30


def test_async_views_ignore_stale_responses_and_share_requests_until_dispose() -> None:
    if shutil.which("node") is None:
        pytest.skip("node not available")
    result = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(SHIM),
            str(METABROWSER_PACKAGE_ROOT),
            str(plugin_dir()),
            MANIFEST_CONTRACTS,
        ],
        capture_output=True,
        text=True,
        timeout=NODE_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)

    assert [call["container"] for call in payload["renderCalls"]] == [
        "second",
        "shared-visual",
        "df-visual",
        "retry-visual",
    ]
    assert payload["renderCalls"][0]["viz"] == {"name": "second"}
    assert payload["renderCalls"][1]["viz"]["name"] == "shared"
    assert payload["renderCalls"][2]["viz"]["name"] == "flow"
    assert payload["renderCalls"][3]["viz"] == {"name": "recovered"}
    assert payload["firstHtml"].startswith('<div class="loading"')
    assert payload["secondHtml"] == "rendered:second"
    assert payload["sharedVisualHtml"] == "rendered:shared"
    assert payload["runDirFlowRequestCount"] == 1
    df_html = payload["dataFlowHtml"]
    assert "Rendered with validation warnings (1)" in df_html
    assert "test_warn: missing optional artifact" in df_html
    # Source URL with empty endpoints must render once, never duplicated.
    assert df_html.count("https://root.example.com/api ↗") == 1
    # Composite child source_id 'a' must not overwrite root step's 'Root Source A'.
    assert "sub::child_step" in df_html
    root_row = df_html.split("<code>root_step</code>", 1)[1].split("</tr>", 1)[0]
    assert "Root Source A" in root_row
    assert "Child Source A" not in root_row
    assert "published_out" in df_html
    assert "sidekick unavailable" in payload["failedVisualHtml"]
    assert payload["retryVisualHtml"] == "rendered:recovered"
    assert payload["logHtml"] == "agent-log:rendered"
    assert payload["rawLogHtml"] == "agent-log:raw"
    assert payload["secondChartsHtml"] == "charts:pool"
    assert "No stats data available" in payload["secondStatsHtml"]
    assert payload["freshChartsHtml"] == "charts:fresh-pool"
    assert payload["vizModelRequestCount"] == 1
    assert payload["failedVizModelRequestCount"] == 2
    assert payload["chartRequestCount"] == 2
    assert payload["statsRequestCount"] == 1
    assert payload["statsRequestKeys"] == ["/api/plugin/metaproc/stats?path=run"]
    # MetabrowserCharts keys Chart.js instances by container, so the plugin must pass
    # the container the host disposes; a bare dispose() destroys nothing.
    assert payload["chartDisposedContainers"] == ["second-charts"]
    assert payload["chartRenderCalls"] == 2
    assert payload["runtimeRequestCount"] == 1
    assert "Runtime tasks and outputs" in payload["resourceHtml"]
    assert "batch / collect / alpha" in payload["resourceHtml"]
    assert "runs/current/report.md" in payload["resourceHtml"]
    assert "result-not-validated" in payload["resourceHtml"]
    # R33: a run with absent declared state must not render like a fully covered run.
    assert "Missing runtime coverage (2)" in payload["resourceHtml"]
    assert "batch / publish" in payload["resourceHtml"]
    assert "declared task has no durable state" in payload["resourceHtml"]
    assert "batch / review" in payload["resourceHtml"]
    assert "declared child scope has no durable state" in payload["resourceHtml"]
    assert payload["pluginLoadCalls"] == ["markdown", "agents", "agents"]
    # One per Charts render: two shared renders and the fresh one after dispose.
    assert payload["ensureAssetCalls"] == ["chart", "chart", "chart"]
    assert payload["renderedViewRegistered"] is True
    assert payload["sourceViewRegistered"] is True
