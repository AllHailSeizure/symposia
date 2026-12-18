"""Reusable agent files and seat precedence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from symposium.agents import AgentRegistry, resolve_seat
from symposium.models import DEFAULT_NETWORK, DEFAULT_TIMEOUT_SECONDS


def _write(directory: Path, payload: dict[str, object]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    name = str(payload["name"])
    (directory / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_repo_definition_replaces_global_and_lists_source(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    repo_dir = tmp_path / "repo"
    _write(
        global_dir,
        {
            "name": "skeptic",
            "backend": "codex",
            "model": "global-model",
            "effort": "low",
            "network": True,
            "instructions": "global instructions",
            "timeout_seconds": 50,
        },
    )
    _write(
        global_dir,
        {
            "name": "optimist",
            "backend": "cursor",
            "model": "opt-model",
            "instructions": "look for what works",
        },
    )
    _write(
        repo_dir,
        {
            "name": "skeptic",
            "backend": "cursor",
            "instructions": "repo instructions",
        },
    )
    registry = AgentRegistry(global_dir=global_dir, repo_dir=repo_dir, discover=False)
    loaded = registry.load()
    assert set(loaded) == {"skeptic", "optimist"}
    skeptic = loaded["skeptic"]
    assert skeptic.source == "repo"
    assert skeptic.backend == "cursor"
    assert skeptic.model is None
    assert skeptic.effort is None
    assert skeptic.network is None
    assert skeptic.timeout_seconds is None
    assert skeptic.instructions == "repo instructions"
    assert loaded["optimist"].source == "global"
    assert loaded["optimist"].model == "opt-model"


def test_missing_directories_yield_no_agents(tmp_path: Path) -> None:
    registry = AgentRegistry(
        global_dir=tmp_path / "missing-global",
        repo_dir=tmp_path / "missing-repo",
        discover=False,
    )
    assert registry.load() == {}


def test_invalid_agent_file_raises(tmp_path: Path) -> None:
    directory = tmp_path / "agents"
    directory.mkdir()
    (directory / "broken.json").write_text("{", encoding="utf-8")
    registry = AgentRegistry(global_dir=directory, repo_dir=tmp_path / "empty", discover=False)
    with pytest.raises(ValueError, match="not valid JSON"):
        registry.load()

    (directory / "broken.json").write_text(json.dumps({"name": "no-backend"}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing a backend"):
        registry.load()


def test_precedence_per_call_over_agent_over_defaults(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    _write(
        global_dir,
        {
            "name": "skeptic",
            "backend": "codex",
            "model": "gpt-5.3-codex",
            "effort": "low",
            "network": True,
            "instructions": "Challenge assumptions.",
            "timeout_seconds": 50,
        },
    )
    agents = AgentRegistry(global_dir=global_dir, repo_dir=tmp_path / "repo", discover=False).load()

    named = resolve_seat("skeptic", agents)
    assert named.kind == "agent"
    assert named.backend == "codex"
    assert named.model == "gpt-5.3-codex"
    assert named.network is True
    assert named.timeout_seconds == 50
    assert named.instructions == "Challenge assumptions."

    human = resolve_seat("human", agents)
    host = resolve_seat("host", agents)
    assert human.kind == "human" and human.backend is None
    assert host.kind == "host" and host.backend is None
    assert human.network is DEFAULT_NETWORK
    assert human.timeout_seconds == DEFAULT_TIMEOUT_SECONDS
    assert host.network is False
    assert host.timeout_seconds == 300

    overridden = resolve_seat(
        {
            "name": "skeptic-2",
            "agent": "skeptic",
            "model": "override-model",
            "network": False,
            "timeout_seconds": 10,
        },
        agents,
    )
    assert overridden.name == "skeptic-2"
    assert overridden.agent_name == "skeptic"
    assert overridden.kind == "agent"
    assert overridden.backend == "codex"
    assert overridden.model == "override-model"
    assert overridden.effort == "low"
    assert overridden.network is False
    assert overridden.timeout_seconds == 10
    assert overridden.instructions == "Challenge assumptions."

    inline = resolve_seat(
        {
            "name": "ada",
            "kind": "agent",
            "backend": "cursor",
            "model": "composer",
            "effort": "high",
            "network": True,
            "instructions": "be brief",
            "timeout_seconds": 15,
        },
        agents,
    )
    assert inline.backend == "cursor"
    assert inline.model == "composer"
    assert inline.effort == "high"
    assert inline.network is True
    assert inline.timeout_seconds == 15
    assert inline.agent_name is None

    facilitated = resolve_seat(
        {"name": "facilitator", "kind": "host", "backend": "codex", "instructions": "keep time"},
        agents,
    )
    assert facilitated.kind == "host"
    assert facilitated.backend == "codex"
    assert facilitated.network is DEFAULT_NETWORK
    assert facilitated.timeout_seconds == DEFAULT_TIMEOUT_SECONDS


def test_unknown_agent_and_bad_shapes(tmp_path: Path) -> None:
    agents = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=tmp_path / "r",
        discover=False,
    ).load()
    with pytest.raises(ValueError, match="Unknown agent"):
        resolve_seat("missing", agents)
    with pytest.raises(ValueError, match="kind is required"):
        resolve_seat({"name": "ada"}, agents)
    with pytest.raises(ValueError, match="needs a backend"):
        resolve_seat({"name": "ada", "kind": "agent"}, agents)
    with pytest.raises(ValueError, match="string or an object"):
        resolve_seat(3, agents)  # type: ignore[arg-type]
