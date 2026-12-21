"""Agent Plugin manifests and the Codex marketplace copy."""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path

from symposia.agents import BUILTIN_PERSONA_NAMES, load_builtin_personas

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


def test_package_data_includes_builtin_personas() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'symposia = ["personas/*.json"]' in pyproject
    root = files("symposia").joinpath("personas")
    loaded = load_builtin_personas()
    assert set(loaded) == set(BUILTIN_PERSONA_NAMES)
    for name in BUILTIN_PERSONA_NAMES:
        resource = root.joinpath(f"{name}.json")
        assert resource.is_file(), name
        payload = json.loads(resource.read_text(encoding="utf-8"))
        assert payload["name"] == name
        assert "backend" not in payload
        assert "model" not in payload
