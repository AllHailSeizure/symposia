"""Reusable agent files and seat precedence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from symposia.agents import (
    AgentDefinition,
    AgentRegistry,
    load_builtin_personas,
    resolve_extends,
    resolve_seat,
)
from symposia.config import ServerDefaults, load_server_defaults
from symposia.models import DEFAULT_NETWORK, DEFAULT_TIMEOUT_SECONDS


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
    assert {"skeptic", "optimist"} <= set(loaded)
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


def test_missing_directories_still_load_builtin_personas(tmp_path: Path) -> None:
    registry = AgentRegistry(
        global_dir=tmp_path / "missing-global",
        repo_dir=tmp_path / "missing-repo",
        discover=False,
    )
    loaded = registry.load()
    assert set(loaded) == {
        "architect",
        "problem-finder",
        "researcher",
        "simplifier",
        "synthesizer",
    }
    assert all(agent.source == "builtin" for agent in loaded.values())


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


BUILTIN_EXPECTATIONS = {
    "architect": {
        "network": False,
        "phrases": (
            "concrete approaches, boundaries, and trade-offs",
            "at least two meaningfully different options",
            "reversible vs. hard-to-undo",
        ),
    },
    "problem-finder": {
        "network": False,
        "phrases": (
            "real failure modes, hidden assumptions, and edge cases",
            "exact mechanism of each failure",
            "never invent disagreement",
        ),
    },
    "researcher": {
        "network": True,
        "phrases": (
            "prior art, algorithms, and external constraints",
            "verify APIs, math, or standards",
            "verified facts from open unknowns",
        ),
    },
    "simplifier": {
        "network": False,
        "phrases": (
            "over-engineering and scope creep",
            "removed, deferred, or handled by existing tools",
            "what is being given up",
        ),
    },
    "synthesizer": {
        "network": False,
        "phrases": (
            "crisp, executable plan",
            "without guessing",
            "settled decisions, open questions, and unresolved dissent",
        ),
    },
}


def test_builtin_personas_are_model_and_backend_agnostic() -> None:
    loaded = load_builtin_personas()
    assert set(loaded) == set(BUILTIN_EXPECTATIONS)
    for name, expected in BUILTIN_EXPECTATIONS.items():
        agent = loaded[name]
        assert agent.source == "builtin"
        assert agent.origin == "builtin"
        assert agent.backend is None
        assert agent.model is None
        assert agent.effort is None
        assert agent.network is expected["network"]
        assert agent.instructions is not None
        for phrase in expected["phrases"]:
            assert phrase in agent.instructions
        raw = json.loads(
            (Path(__file__).resolve().parents[1] / "src" / "symposia" / "personas" / f"{name}.json")
            .read_text(encoding="utf-8")
        )
        assert "backend" not in raw
        assert "model" not in raw


def test_builtin_personas_resolve_backend_from_server_default(tmp_path: Path) -> None:
    defaults = ServerDefaults(backend="cursor", network=False, timeout_seconds=300)
    registry = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=tmp_path / "r",
        discover=False,
    )
    agents = registry.load()
    architect = agents["architect"]
    assert architect.backend is None
    seat = resolve_seat("architect", agents, defaults)
    assert seat.backend == "cursor"
    assert seat.network is False
    assert seat.instructions is not None
    assert "trade-offs" in seat.instructions

    registry_with_default = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=tmp_path / "r",
        discover=False,
        config_path=tmp_path / "config.json",
    )
    (tmp_path / "config.json").write_text(
        json.dumps({"default_backend": "codex"}),
        encoding="utf-8",
    )
    loaded = registry_with_default.load()
    assert loaded["architect"].backend == "codex"
    assert loaded["researcher"].backend == "codex"
    assert loaded["researcher"].network is True
    resolved = resolve_seat("researcher", loaded, registry_with_default.server_defaults())
    assert resolved.backend == "codex"
    assert resolved.network is True


def test_server_default_backend_env_overrides_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"default_backend": "cursor"}), encoding="utf-8")
    monkeypatch.setenv("SYMPOSIA_DEFAULT_BACKEND", "codex")
    defaults = load_server_defaults(config_path, read_file=True, read_env=True)
    assert defaults.backend == "codex"

    monkeypatch.delenv("SYMPOSIA_DEFAULT_BACKEND")
    from_file = load_server_defaults(config_path, read_file=True, read_env=True)
    assert from_file.backend == "cursor"

    missing = load_server_defaults(tmp_path / "missing.json", read_file=True, read_env=True)
    assert missing.backend is None
    assert missing.network is DEFAULT_NETWORK
    assert missing.timeout_seconds == DEFAULT_TIMEOUT_SECONDS


def test_personal_override_beats_server_default(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    _write(
        global_dir,
        {
            "name": "architect",
            "extends": "architect",
            "backend": "cursor",
            "append_instructions": "Prefer the project's existing module boundaries.",
        },
    )
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"default_backend": "codex"}), encoding="utf-8")
    registry = AgentRegistry(
        global_dir=global_dir,
        repo_dir=tmp_path / "repo",
        discover=False,
        config_path=config_path,
    )
    loaded = registry.load()
    architect = loaded["architect"]
    assert architect.source == "global"
    assert architect.origin == "builtin"
    assert architect.backend == "cursor"
    assert architect.instructions is not None
    assert "trade-offs" in architect.instructions
    assert "existing module boundaries" in architect.instructions
    seat = resolve_seat(
        {"agent": "architect", "backend": "codex"},
        loaded,
        registry.server_defaults(),
    )
    assert seat.backend == "codex"


def test_resolution_order_repo_then_user_then_builtin(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    repo_dir = tmp_path / "repo"
    _write(
        global_dir,
        {
            "name": "architect",
            "extends": "architect",
            "backend": "codex",
            "instructions": "user architect",
        },
    )
    _write(
        global_dir,
        {
            "name": "simplifier",
            "extends": "simplifier",
            "backend": "cursor",
            "append_instructions": "user simplifier context",
        },
    )
    _write(
        repo_dir,
        {
            "name": "architect",
            "extends": "architect",
            "backend": "cursor",
            "instructions": "repo architect",
        },
    )
    loaded = AgentRegistry(global_dir=global_dir, repo_dir=repo_dir, discover=False).load()
    assert loaded["architect"].source == "repo"
    assert loaded["architect"].backend == "cursor"
    assert loaded["architect"].instructions == "repo architect"
    assert loaded["simplifier"].source == "global"
    assert loaded["simplifier"].backend == "cursor"
    assert loaded["simplifier"].instructions is not None
    assert "over-engineering" in loaded["simplifier"].instructions
    assert "user simplifier context" in loaded["simplifier"].instructions
    assert loaded["researcher"].source == "builtin"
    assert loaded["researcher"].backend is None

    per_call = resolve_seat(
        {"agent": "architect", "backend": "codex", "instructions": "call architect"},
        loaded,
    )
    assert per_call.backend == "codex"
    assert per_call.instructions == "call architect"


def test_repo_allowlist_and_allow_repo_agents_flag(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    other_repo = tmp_path / "other"
    _write(repo_dir, {"name": "local-reviewer", "backend": "codex", "instructions": "repo"})
    _write(other_repo, {"name": "other-reviewer", "backend": "cursor", "instructions": "other"})

    enabled = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=repo_dir,
        discover=False,
        allow_repo_agents=True,
    ).load()
    assert "local-reviewer" in enabled

    restricted = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=repo_dir,
        discover=False,
        allow_repo_agents=False,
    ).load()
    assert "local-reviewer" not in restricted
    assert "architect" in restricted

    allowlisted = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=repo_dir,
        discover=False,
        allow_repo_agents=False,
        repo_agent_allowlist=[repo_dir],
    ).load()
    assert allowlisted["local-reviewer"].source == "repo"

    denied = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=repo_dir,
        discover=False,
        allow_repo_agents=False,
        repo_agent_allowlist=[other_repo],
    ).load()
    assert "local-reviewer" not in denied


def test_extends_replaces_or_appends_instructions(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    _write(
        global_dir,
        {
            "name": "project-architect",
            "extends": "architect",
            "backend": "codex",
            "instructions": "Use the payments RFC as the source of truth.",
        },
    )
    _write(
        global_dir,
        {
            "name": "project-simplifier",
            "extends": "simplifier",
            "backend": "codex",
            "append_instructions": "This service already has a feature-flag client.",
        },
    )
    loaded = AgentRegistry(
        global_dir=global_dir,
        repo_dir=tmp_path / "repo",
        discover=False,
    ).load()
    replaced = loaded["project-architect"]
    assert replaced.instructions == "Use the payments RFC as the source of truth."
    assert replaced.network is False
    appended = loaded["project-simplifier"]
    assert appended.instructions is not None
    assert appended.instructions.startswith("Cut over-engineering")
    assert "feature-flag client" in appended.instructions
    builtin = load_builtin_personas()["simplifier"].instructions
    assert builtin is not None
    assert builtin in appended.instructions


def test_extends_rejects_unknown_parent_and_cycles(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    _write(
        global_dir,
        {"name": "custom", "extends": "not-a-template", "backend": "codex"},
    )
    registry = AgentRegistry(global_dir=global_dir, repo_dir=tmp_path / "repo", discover=False)
    with pytest.raises(ValueError, match="Unknown parent template"):
        registry.load()

    looping = AgentDefinition(
        name="loop-a",
        backend=None,
        model=None,
        effort=None,
        network=None,
        instructions="a",
        timeout_seconds=None,
        source="builtin",
        origin="builtin",
        extends="loop-b",
    )
    other = AgentDefinition(
        name="loop-b",
        backend=None,
        model=None,
        effort=None,
        network=None,
        instructions="b",
        timeout_seconds=None,
        source="builtin",
        origin="builtin",
        extends="loop-a",
    )
    child = AgentDefinition(
        name="child",
        backend="codex",
        model=None,
        effort=None,
        network=None,
        instructions=None,
        timeout_seconds=None,
        source="global",
        origin="builtin",
        extends="loop-a",
    )
    with pytest.raises(ValueError, match="cycle"):
        resolve_extends(child, {"loop-a": looping, "loop-b": other})


def test_grokbot_user_override_ignores_cli_fields(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    _write(
        global_dir,
        {
            "name": "architect",
            "extends": "architect",
            "backend": "grokbot",
            "webhook_url": "https://example.invalid/hook",
            "model": "should-ignore",
            "effort": "high",
            "network": True,
            "append_instructions": "Speak as the project's architect.",
        },
    )
    loaded = AgentRegistry(
        global_dir=global_dir,
        repo_dir=tmp_path / "repo",
        discover=False,
    ).load()
    architect = loaded["architect"]
    assert architect.backend == "grokbot"
    assert architect.model is None
    assert architect.effort is None
    assert architect.network is None
    assert architect.instructions is not None
    assert "trade-offs" in architect.instructions
    assert "project's architect" in architect.instructions


def test_repo_and_per_call_reject_grokbot_webhook_config(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _write(
        repo_dir,
        {
            "name": "remote",
            "backend": "codex",
            "webhook_url": "https://example.invalid/hook",
        },
    )
    registry = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=repo_dir,
        discover=False,
    )
    with pytest.raises(ValueError, match="Grok Bot webhook configuration"):
        registry.load()

    _write(repo_dir, {"name": "remote", "backend": "grokbot"})
    with pytest.raises(ValueError, match="user-level configuration"):
        registry.load()

    agents = AgentRegistry(
        global_dir=tmp_path / "g",
        repo_dir=tmp_path / "empty",
        discover=False,
    ).load()
    with pytest.raises(ValueError, match="Grok Bot webhook configuration"):
        resolve_seat(
            {
                "name": "remote",
                "kind": "agent",
                "backend": "codex",
                "webhook_url": "https://example.invalid/hook",
            },
            agents,
        )
    with pytest.raises(ValueError, match="user-level configuration"):
        resolve_seat(
            {"name": "remote", "kind": "agent", "backend": "grokbot"},
            agents,
        )


def test_list_agents_includes_builtins_origin_and_overrides(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    _write(
        global_dir,
        {
            "name": "architect",
            "extends": "architect",
            "backend": "codex",
            "append_instructions": "Stay within the current package.",
        },
    )
    loaded = AgentRegistry(
        global_dir=global_dir,
        repo_dir=tmp_path / "repo",
        discover=False,
    ).load()
    listed = {name: agent.to_dict() for name, agent in loaded.items()}
    assert listed["architect"]["source"] == "global"
    assert listed["architect"]["origin"] == "builtin"
    assert listed["architect"]["extends"] == "architect"
    assert listed["architect"]["backend"] == "codex"
    assert listed["researcher"]["source"] == "builtin"
    assert listed["researcher"]["origin"] == "builtin"
    assert listed["researcher"]["network"] is True
    assert listed["researcher"]["backend"] is None
    assert listed["problem-finder"]["source"] == "builtin"
