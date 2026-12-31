"""Phase 3h — end-to-end plugin discovery + registration.

Real flow exercised here: the SDK source loads, every built-in plugin's
``index.js`` runs, the metaproc plugin's ``index.js`` runs, and the
resulting view registry covers every (kind, viewId) declared in any
loaded manifest. If a manifest declares a ``[[view]]`` block but no
``registerView`` call lands for it, the plugin's contract is broken
and the shell would paint "Unknown view" for that file.

We use Node's ``vm`` module via subprocess (see ``tests/dom/load_plugins.js``)
instead of jsdom — the SDK only needs ``window`` + a tiny ``document``
stub at registration time, so a real DOM would add 150 MB of test deps
for negligible gain.

The directory fixture under tests/fixtures/sample_plugin/ must pass
CLI discovery via METABROWSER_PLUGINS_DIRS and register its declared
view through the SDK.
"""

from __future__ import annotations

import importlib.metadata
import importlib.resources
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from metaproc.metabrowser_plugin import plugin_dir
from tests.plugin_manifest_contract import manifest_contracts_json

METABROWSER_PACKAGE_ROOT = Path(str(importlib.resources.files("metabrowser")))
METAPROC_PLUGIN_ROOT = plugin_dir()
EXTRA_PLUGINS_DIR = Path(__file__).resolve().parent / "fixtures"
LOADER_JS = Path(__file__).resolve().parent / "dom" / "load_metabrowser_plugins.js"
MANIFEST_CONTRACTS = manifest_contracts_json(
    METABROWSER_PACKAGE_ROOT,
    METAPROC_PLUGIN_ROOT,
)
NODE_SUBPROCESS_TIMEOUT_SECONDS = 30


def _has_node() -> bool:
    return shutil.which("node") is not None


@pytest.fixture
def shim_output() -> dict[str, Any]:
    """Run the JS shim against the installed package resources."""
    if not _has_node():
        pytest.skip("node not available; skipping JS-side plugin shim")
    result = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(LOADER_JS),
            str(METABROWSER_PACKAGE_ROOT),
            str(METAPROC_PLUGIN_ROOT),
            MANIFEST_CONTRACTS,
        ],
        capture_output=True,
        text=True,
        timeout=NODE_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, (
        f"shim exited {result.returncode}: stderr={result.stderr!r} stdout={result.stdout!r}"
    )
    last_line = result.stdout.strip().splitlines()[-1]
    return json.loads(last_line)


def test_shim_loads_every_builtin_plugin(shim_output: dict[str, Any]) -> None:
    """Core built-in plugins (markdown, agents, binary, text,
    unknown_jsonl) load + run their index.js."""
    plugins = shim_output["plugins"]
    for expected in ("markdown", "agents", "binary", "text", "unknown_jsonl"):
        assert expected in plugins, f"plugin {expected!r} should load; got {plugins!r}"


def test_shim_loads_metaproc_plugin(shim_output: dict[str, Any]) -> None:
    plugins = shim_output["plugins"]
    assert "metaproc" in plugins


def test_shim_loads_metaproc_visual_assets(shim_output: dict[str, Any]) -> None:
    assert shim_output["metaproc_viz_loaded"] is True
    assert shim_output["metaproc_domain_views_loaded"] is True
    assert shim_output["metaproc_domain_view_handlers_loaded"] is True
    assert shim_output["metaproc_visual_has_dispose"] is True
    assert shim_output["metaproc_charts_has_dispose"] is True


def test_shim_reports_no_load_errors(shim_output: dict[str, Any]) -> None:
    """Every plugin's IIFE should evaluate cleanly. A non-empty errors
    list means an index.js threw at module-load time."""
    errs = shim_output["errors"]
    assert errs == [], f"plugin index.js errors at load: {errs!r}"


def test_every_declared_view_has_a_registration(shim_output: dict[str, Any]) -> None:
    """For each [[view]] block in any loaded plugin's manifest, the
    plugin's index.js (or another plugin's) must call registerView for
    the matching (kind, viewId). Missing registrations would show
    'Unknown view' in the actual shell.
    """
    missing = [
        f"({r['kind']}, {r['view']})" for r in shim_output["registrations"] if not r["registered"]
    ]
    assert missing == [], (
        "manifests declare these views but no registerView fired:\n  " + "\n  ".join(missing)
    )


def test_no_render_time_namespace_violations(shim_output: dict[str, Any]) -> None:
    """The render-time-only namespace rule: a plugin's top-level IIFE
    MUST NOT dereference mb.builtins.<other> unless <other> already
    loaded. The shim tracks every load-time read of mb.builtins.<X>;
    a read that resolved to undefined is a foot-gun (the consumer will
    explode the moment it tries to use the value). See
    metabrowser-plugins.md → "Render-time-only namespace rule".
    """
    violations = shim_output.get("namespace_violations", [])
    assert violations == [], (
        "plugins read another plugin's mb.builtins namespace at script-load "
        "time and got undefined; move the access inside a render() callback. "
        f"Violations: {violations!r}"
    )


def test_namespace_rule_is_enforced(tmp_path: Path) -> None:
    """The enforcement actually trips on a violating fixture: a plugin
    that reads mb.builtins.nonexistent at top level should produce a
    namespace_violations entry.
    """
    if not _has_node():
        pytest.skip("node not available")
    bad = tmp_path / "bad_plugin"
    bad.mkdir()
    (bad / "manifest.toml").write_text(
        '[plugin]\nname = "bad_plugin"\n[[kind]]\nid = "bad"\n'
        'match = { ext = ".bad" }\n[[view]]\nkind = "bad"\nid = "v"\nlabel = "V"\n'
    )
    (bad / "index.js").write_text(
        "(function() {\n"
        "  var mb = window.metabrowser;\n"
        "  // Top-level read of an unloaded namespace — the foot-gun.\n"
        "  var probe = mb.builtins.nonexistent;\n"
        "  void probe;\n"
        "  mb.registerView('bad', 'v', { render: function () {} });\n"
        "})();\n"
    )
    result = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(LOADER_JS),
            str(METABROWSER_PACKAGE_ROOT),
            str(METAPROC_PLUGIN_ROOT),
            manifest_contracts_json(
                METABROWSER_PACKAGE_ROOT,
                METAPROC_PLUGIN_ROOT,
                extra_dirs=(tmp_path,),
            ),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=NODE_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, f"shim failed: {result.stderr!r}"
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    violations = payload.get("namespace_violations", [])
    assert any(v["plugin"] == "bad_plugin" and v["key"] == "nonexistent" for v in violations), (
        f"expected to flag bad_plugin reading mb.builtins.nonexistent; got {violations!r}"
    )


def test_extra_plugins_dir_is_discovered_by_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Exercise the installed CLI even when Node is unavailable."""
    monkeypatch.setenv("METABROWSER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("METABROWSER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("METABROWSER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("METABROWSER_RECORD_RECENT", "0")
    monkeypatch.setenv("METABROWSER_PLUGINS_DIRS", str(EXTRA_PLUGINS_DIR))
    # Load the console script from this interpreter, even if PATH has a different metab.
    metab = importlib.metadata.distribution("metabrowser").entry_points["metab"].load()
    monkeypatch.setattr(sys, "argv", ["metab", "plugins", "show", "sample_plugin", "--json"])
    with pytest.raises(SystemExit) as exit_status:
        metab()
    captured = capsys.readouterr()
    assert exit_status.value.code == 0, f"stdout={captured.out!r} stderr={captured.err!r}"
    plugin = json.loads(captured.out)["plugin"]
    assert Path(plugin["static_root"]) == EXTRA_PLUGINS_DIR / "sample_plugin"


def test_extra_plugins_dir_is_loaded() -> None:
    """Check the view registered by the directory plugin in the JavaScript SDK."""
    if not _has_node():
        pytest.skip("node not available")
    result = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(LOADER_JS),
            str(METABROWSER_PACKAGE_ROOT),
            str(METAPROC_PLUGIN_ROOT),
            manifest_contracts_json(
                METABROWSER_PACKAGE_ROOT,
                METAPROC_PLUGIN_ROOT,
                extra_dirs=(EXTRA_PLUGINS_DIR,),
            ),
            str(EXTRA_PLUGINS_DIR),
        ],
        capture_output=True,
        text=True,
        timeout=NODE_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["errors"] == []
    assert "sample_plugin" in payload["plugins"]
    assert {"kind": "sample-doc", "view": "preview", "registered": True} in payload["registrations"]


def test_symlinked_plugin_roots_and_extra_dirs_load(tmp_path: Path) -> None:
    """Symlinked plugin roots and extra_dirs resolve via fs.realpathSync to match
    Python's Path.resolve() manifest-contract keys."""
    if not _has_node():
        pytest.skip("node not available")
    sym_metabrowser = tmp_path / "sym_metabrowser"
    sym_metabrowser.symlink_to(METABROWSER_PACKAGE_ROOT, target_is_directory=True)
    sym_metaproc = tmp_path / "sym_metaproc"
    sym_metaproc.symlink_to(METAPROC_PLUGIN_ROOT, target_is_directory=True)

    real_extra = tmp_path / "real_extra"
    plugin = real_extra / "sym_extra_plugin"
    plugin.mkdir(parents=True)
    (plugin / "manifest.toml").write_text(
        '[plugin]\nname = "sym_extra_plugin"\nextra_scripts = ["helper.js"]\n'
        '[[kind]]\nid = "sym-extra"\nmatch = { ext = ".symextra" }\n'
        '[[view]]\nkind = "sym-extra"\nid = "v"\nlabel = "V"\n'
    )
    (plugin / "helper.js").write_text("window.__symExtraHelperLoaded = true;\n")
    (plugin / "index.js").write_text(
        "(function() {\n"
        "  if (!window.__symExtraHelperLoaded) { throw new Error('helper missing'); }\n"
        "  window.metabrowser.registerView('sym-extra', 'v', { render: function () {} });\n"
        "})();\n"
    )

    elsewhere_plugin = tmp_path / "elsewhere_plugin"
    elsewhere_plugin.mkdir()
    (elsewhere_plugin / "manifest.toml").write_text(
        '[plugin]\nname = "linked_plugin"\n'
        '[[kind]]\nid = "linked-kind"\nmatch = { ext = ".linked" }\n'
        '[[view]]\nkind = "linked-kind"\nid = "v"\nlabel = "V"\n'
    )
    (elsewhere_plugin / "index.js").write_text(
        "(function() {\n"
        "  window.metabrowser.registerView('linked-kind', 'v', { render: function () {} });\n"
        "})();\n"
    )
    (real_extra / "linked_plugin").symlink_to(elsewhere_plugin, target_is_directory=True)

    sym_extra = tmp_path / "sym_extra"
    sym_extra.symlink_to(real_extra, target_is_directory=True)

    result = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(LOADER_JS),
            str(sym_metabrowser),
            str(sym_metaproc),
            manifest_contracts_json(
                sym_metabrowser,
                sym_metaproc,
                extra_dirs=(sym_extra,),
            ),
            str(sym_extra),
        ],
        capture_output=True,
        text=True,
        timeout=NODE_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, f"shim failed: {result.stderr!r}"
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["errors"] == []
    assert "metaproc" in payload["plugins"]
    assert "sym_extra_plugin" in payload["plugins"]
    assert "linked_plugin" in payload["plugins"]
    assert all(r["registered"] for r in payload["registrations"])


@pytest.mark.parametrize("escape_mode", ["extra_script", "index", "esm_import"])
def test_symlink_escaping_plugin_root_is_rejected(tmp_path: Path, escape_mode: str) -> None:
    """A script or ES-module import symlink escaping outside its resolved plugin root
    is rejected before execution."""
    if not _has_node():
        pytest.skip("node not available")
    outside = tmp_path / "outside.js"
    outside.write_text('console.error("ESCAPED_SENTINEL");\n')

    extra_dir = tmp_path / "extra"
    plugin = extra_dir / "escape_plugin"
    plugin.mkdir(parents=True)

    extra_scripts_toml = 'extra_scripts = ["escape.js"]\n' if escape_mode == "extra_script" else ""
    (plugin / "manifest.toml").write_text(
        f'[plugin]\nname = "escape_plugin"\n{extra_scripts_toml}'
        '[[kind]]\nid = "esc"\nmatch = { ext = ".esc" }\n'
        '[[view]]\nkind = "esc"\nid = "v"\nlabel = "V"\n'
    )
    if escape_mode == "extra_script":
        (plugin / "escape.js").symlink_to(outside)
        (plugin / "index.js").write_text(
            "window.metabrowser.registerView('esc', 'v', { render: function () {} });\n"
        )
    elif escape_mode == "index":
        (plugin / "index.js").symlink_to(outside)
    else:
        (plugin / "escape.js").symlink_to(outside)
        (plugin / "index.js").write_text('import "./escape.js";\n')

    result = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(LOADER_JS),
            str(METABROWSER_PACKAGE_ROOT),
            str(METAPROC_PLUGIN_ROOT),
            manifest_contracts_json(
                METABROWSER_PACKAGE_ROOT,
                METAPROC_PLUGIN_ROOT,
                extra_dirs=(extra_dir,),
            ),
            str(extra_dir),
        ],
        capture_output=True,
        text=True,
        timeout=NODE_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode != 0, f"expected escape rejection; stdout={result.stdout!r}"
    assert "escapes plugin root" in result.stderr
    assert "ESCAPED_SENTINEL" not in result.stderr
