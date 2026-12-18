"""Reusable agent definitions loaded from JSON files.

Global files live in ``~/.symposium/agents``. A repository file in
``<repo>/.symposium/agents`` replaces a global definition of the same name.
Seat resolution then applies per-call overrides on top of that definition,
and fills anything still unset from the server defaults.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from symposium.models import (
    BACKENDS,
    DEFAULT_NETWORK,
    DEFAULT_TIMEOUT_SECONDS,
    KINDS,
)


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    name: str
    backend: str
    model: str | None
    effort: str | None
    network: bool | None
    instructions: str | None
    timeout_seconds: int | None
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "backend": self.backend,
            "model": self.model,
            "effort": self.effort,
            "network": self.network,
            "instructions": self.instructions,
            "timeout_seconds": self.timeout_seconds,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class SeatDraft:
    name: str
    kind: str
    agent_name: str | None
    backend: str | None
    model: str | None
    effort: str | None
    network: bool
    instructions: str | None
    timeout_seconds: int


def find_repo_root(start: Path | None = None) -> Path | None:
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


class AgentRegistry:
    """Load global and per-repo agent JSON files.

    Pass ``global_dir`` or ``repo_dir`` to pin the directories. When a
    directory argument is omitted, the standard location is used.
    """

    def __init__(
        self,
        global_dir: Path | None = None,
        repo_dir: Path | None = None,
        *,
        discover: bool = True,
    ) -> None:
        if global_dir is None and discover:
            global_dir = Path.home() / ".symposium" / "agents"
        if repo_dir is None and discover:
            root = find_repo_root()
            repo_dir = (root / ".symposium" / "agents") if root is not None else None
        self.global_dir = Path(global_dir) if global_dir is not None else None
        self.repo_dir = Path(repo_dir) if repo_dir is not None else None

    def load(self) -> dict[str, AgentDefinition]:
        found: dict[str, AgentDefinition] = {}
        for source, directory in (("global", self.global_dir), ("repo", self.repo_dir)):
            if directory is None or not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.json")):
                agent = load_agent_file(path, source)
                found[agent.name] = agent
        return found


def load_agent_file(path: Path, source: str) -> AgentDefinition:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Agent file {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Agent file {path} must contain a JSON object")
    name = _optional_str(data.get("name"), f"{path} name")
    if not name:
        raise ValueError(f"Agent file {path} is missing a name")
    if "backend" not in data or not data.get("backend"):
        raise ValueError(f"Agent file {path} is missing a backend")
    backend = _optional_str(data.get("backend"), f"{path} backend")
    if backend not in BACKENDS:
        raise ValueError(f"Agent file {path} has unsupported backend {backend!r}")
    network = data["network"] if "network" in data else None
    if network is not None and not isinstance(network, bool):
        raise ValueError(f"Agent file {path} network must be a boolean")
    timeout = data["timeout_seconds"] if "timeout_seconds" in data else None
    if timeout is not None:
        timeout = _positive_int(timeout, f"{path} timeout_seconds")
    return AgentDefinition(
        name=name,
        backend=backend,
        model=_optional_str(data.get("model"), f"{path} model"),
        effort=_optional_str(data.get("effort"), f"{path} effort"),
        network=network,
        instructions=_optional_str(data.get("instructions"), f"{path} instructions"),
        timeout_seconds=timeout,
        source=source,
    )


def resolve_seat(spec: Any, agents: Mapping[str, AgentDefinition]) -> SeatDraft:
    """Resolve one seat. Per-call values beat the named agent, which beats defaults."""

    if isinstance(spec, str):
        return _resolve_string(spec.strip(), agents)
    if isinstance(spec, dict):
        return _resolve_mapping(spec, agents)
    raise ValueError("Each seat must be a string or an object")


def _resolve_string(name: str, agents: Mapping[str, AgentDefinition]) -> SeatDraft:
    if not name:
        raise ValueError("Seat name must not be empty")
    if name in {"human", "host"}:
        return SeatDraft(
            name=name,
            kind=name,
            agent_name=None,
            backend=None,
            model=None,
            effort=None,
            network=DEFAULT_NETWORK,
            instructions=None,
            timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
        )
    agent = agents.get(name)
    if agent is None:
        raise ValueError(f"Unknown agent '{name}'")
    return _from_agent(agent, name=agent.name, kind="agent", overrides={})


def _resolve_mapping(spec: Mapping[str, Any], agents: Mapping[str, AgentDefinition]) -> SeatDraft:
    agent: AgentDefinition | None = None
    preset = spec.get("agent")
    if preset is not None:
        if not isinstance(preset, str) or not preset.strip():
            raise ValueError("Seat agent must be a preset name")
        agent = agents.get(preset.strip())
        if agent is None:
            raise ValueError(f"Unknown agent '{preset.strip()}'")
    explicit_name = _optional_str(spec.get("name"), "seat name") if "name" in spec else None
    kind = spec.get("kind")
    if kind is None:
        if agent is not None or spec.get("backend"):
            kind = "agent"
        elif explicit_name in {"human", "host"}:
            kind = explicit_name
        else:
            raise ValueError("Seat kind is required")
    if kind not in KINDS:
        raise ValueError(f"Unsupported seat kind {kind!r}")
    if agent is not None:
        return _from_agent(
            agent,
            name=explicit_name or agent.name,
            kind=kind,
            overrides=spec,
        )
    name = explicit_name or kind
    backend = None if kind == "human" else _optional_backend(spec.get("backend"), "seat backend")
    if kind == "agent" and backend is None:
        raise ValueError(f"Agent seat '{name}' needs a backend")
    return SeatDraft(
        name=name,
        kind=kind,
        agent_name=None,
        backend=backend,
        model=_picked_str(spec, "model", None),
        effort=_picked_str(spec, "effort", None),
        network=_picked_network(spec, None),
        instructions=_picked_str(spec, "instructions", None),
        timeout_seconds=_picked_timeout(spec, None),
    )


def _from_agent(
    agent: AgentDefinition,
    *,
    name: str,
    kind: str,
    overrides: Mapping[str, Any],
) -> SeatDraft:
    if kind not in KINDS:
        raise ValueError(f"Unsupported seat kind {kind!r}")
    backend = agent.backend
    if kind == "human":
        backend = None
    elif "backend" in overrides and overrides.get("backend") is not None:
        backend = _optional_backend(overrides.get("backend"), "seat backend")
    if kind == "agent" and not backend:
        raise ValueError(f"Agent seat '{name}' needs a backend")
    return SeatDraft(
        name=name,
        kind=kind,
        agent_name=agent.name,
        backend=backend,
        model=_picked_str(overrides, "model", agent.model),
        effort=_picked_str(overrides, "effort", agent.effort),
        network=_picked_network(overrides, agent.network),
        instructions=_picked_str(overrides, "instructions", agent.instructions),
        timeout_seconds=_picked_timeout(overrides, agent.timeout_seconds),
    )


def _picked_str(overrides: Mapping[str, Any], field: str, fallback: str | None) -> str | None:
    if field in overrides and overrides[field] is not None:
        return _optional_str(overrides[field], f"seat {field}")
    return fallback


def _picked_network(overrides: Mapping[str, Any], fallback: bool | None) -> bool:
    if "network" in overrides and overrides["network"] is not None:
        value = overrides["network"]
        if not isinstance(value, bool):
            raise ValueError("Seat network must be a boolean")
        return value
    if fallback is not None:
        return fallback
    return DEFAULT_NETWORK


def _picked_timeout(overrides: Mapping[str, Any], fallback: int | None) -> int:
    if "timeout_seconds" in overrides and overrides["timeout_seconds"] is not None:
        return _positive_int(overrides["timeout_seconds"], "seat timeout_seconds")
    if fallback is not None:
        return fallback
    return DEFAULT_TIMEOUT_SECONDS


def _optional_backend(value: Any, label: str) -> str | None:
    if value is None:
        return None
    text = _optional_str(value, label)
    if text is None:
        return None
    if text not in BACKENDS:
        raise ValueError(f"Unsupported backend {text!r}")
    return text


def _optional_str(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    text = value.strip()
    return text or None


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value
