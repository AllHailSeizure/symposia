"""Agent Plugin manifests and the Codex marketplace copy."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODEX_COPY = ROOT / "plugins" / "symposia"


def test_codex_marketplace_copy_matches_root_manifests() -> None:
    for name in ("plugin.json", "mcp.json"):
        assert (CODEX_COPY / name).read_bytes() == (ROOT / name).read_bytes(), name


def test_codex_marketplace_points_at_plugin_subfolder() -> None:
    marketplace = json.loads((ROOT / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
    [entry] = marketplace["plugins"]
    assert entry["name"] == "symposia"
    assert entry["source"] == {"source": "local", "path": "./plugins/symposia"}


def test_plugin_manifest_version_matches_package() -> None:
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{manifest["version"]}"' in pyproject
