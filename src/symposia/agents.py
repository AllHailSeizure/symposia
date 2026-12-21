"""Reusable agent definitions loaded from JSON files and built-in personas.

Resolution order for a named agent is:

1. Per-call seat override
2. Repository ``.symposia/agents`` (local stdio loads these; a restricted
   caller can require an allowlist)
3. User ``~/.symposia/agents``
4. Built-in persona templates shipped with the package
5. Server defaults from ``~/.symposia/config.json`` or
   ``SYMPOSIA_DEFAULT_BACKEND``

A later source replaces an earlier definition of the same name unless the
file sets ``extends`` to a built-in template. ``instructions`` replaces the
template text; ``append_instructions`` adds context without wiping it.

Grok Bot webhook configuration is accepted only from user-level agent files.
Repository files and per-call overrides must not supply those fields.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Any, Iterable, Mapping

from symposia.config import ServerDefaults, default_config_path, load_server_defaults
from symposia.models import (
    BACKENDS,
    DEFAULT_NETWORK,
    DEFAULT_TIMEOUT_SECONDS,
    GROKBOT_BACKEND,
    GROKBOT_CONFIG_FIELDS,
    KINDS,
    USER_BACKENDS,
)

BUILTIN_SOURCE = "builtin"
BUILTIN_PERSONA_NAMES = (
    "architect",
    "problem-finder",
    "researcher",
    "simplifier",
    "synthesizer",
)


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    name: str
    backend: str | None
    model: str | None
    effort: str | None
    network: bool | None
    instructions: str | None
    timeout_seconds: int | None
    source: str
    origin: str = BUILTIN_SOURCE
    extends: str | None = None
    append_instructions: str | None = None
    webhook_url: str | None = None
    webhook_headers: tuple[tuple[str, str], ...] = ()
    webhook_secret: str | None = None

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
            "origin": self.origin,
            "extends": self.extends,
        }

    def webhook_header_map(self) -> dict[str, str]:
        return {key: value for key, value in self.webhook_headers}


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


def load_builtin_personas() -> dict[str, AgentDefinition]:
    """Load the packaged persona templates. They never name a backend or model."""

    root = files("symposia").joinpath("personas")
    found: dict[str, AgentDefinition] = {}
    for name in BUILTIN_PERSONA_NAMES:
        resource = root.joinpath(f"{name}.json")
        if not resource.is_file():
            raise ValueError(f"Built-in persona {name!r} is missing from the package")
        data = json.loads(resource.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Built-in persona {name!r} must contain a JSON object")
        agent = parse_agent_data(data, source=BUILTIN_SOURCE, label=f"built-in persona {name}")
        if agent.name != name:
            raise ValueError(f"Built-in persona file {name}.json must use name {name!r}")
        if agent.backend is not None or agent.model is not None:
            raise ValueError(f"Built-in persona {name!r} must not hardcode a backend or model")
        if agent.extends is not None:
            raise ValueError(f"Built-in persona {name!r} must not extend another template")
        found[name] = agent
    return found


class AgentRegistry:
    """Load built-in, user, and per-repo agent JSON files.

    Pass ``global_dir`` or ``repo_dir`` to pin the directories. When a
    directory argument is omitted, the standard location is used.

    Local stdio mode leaves ``allow_repo_agents`` true. A restricted caller
    can set it false and pass ``repo_agent_allowlist`` so only those
    directories load repository agents.
    """

    def __init__(
        self,
        global_dir: Path | None = None,
        repo_dir: Path | None = None,
        *,
        discover: bool = True,
        allow_repo_agents: bool = True,
        repo_agent_allowlist: Iterable[Path | str] | None = None,
        config_path: Path | None = None,
        include_builtins: bool = True,
        read_env: bool | None = None,
    ) -> None:
        if global_dir is None and discover:
            global_dir = Path.home() / ".symposia" / "agents"
        if repo_dir is None and discover:
            root = find_repo_root()
            repo_dir = (root / ".symposia" / "agents") if root is not None else None
        if config_path is None and discover:
            config_path = default_config_path()
        self.global_dir = Path(global_dir) if global_dir is not None else None
        self.repo_dir = Path(repo_dir) if repo_dir is not None else None
        self.allow_repo_agents = allow_repo_agents
        self.repo_agent_allowlist = tuple(
            Path(item) for item in (repo_agent_allowlist or ())
        )
        self.config_path = Path(config_path) if config_path is not None else None
        self.include_builtins = include_builtins
        self.read_env = discover if read_env is None else read_env
        self.read_config = discover or config_path is not None

    def server_defaults(self) -> ServerDefaults:
        return load_server_defaults(
            self.config_path,
            read_file=self.read_config,
            read_env=self.read_env,
        )

    def repo_agents_enabled(self) -> bool:
        if self.repo_dir is None:
            return False
        if self.allow_repo_agents:
            return True
        if not self.repo_agent_allowlist:
            return False
        resolved = self.repo_dir.resolve()
        for allowed in self.repo_agent_allowlist:
            allowed_resolved = Path(allowed).resolve()
            if resolved == allowed_resolved or _is_relative_to(resolved, allowed_resolved):
                return True
        return False

    def load(self) -> dict[str, AgentDefinition]:
        builtins = load_builtin_personas() if self.include_builtins else {}
        found: dict[str, AgentDefinition] = dict(builtins)
        defaults = self.server_defaults()
        self._load_directory(found, self.global_dir, "global", defaults)
        if self.repo_agents_enabled():
            self._load_directory(found, self.repo_dir, "repo", defaults)
        resolved: dict[str, AgentDefinition] = {}
        for name, agent in found.items():
            resolved[name] = apply_agent_defaults(
                resolve_extends(agent, builtins),
                defaults,
            )
        return resolved

    def _load_directory(
        self,
        found: dict[str, AgentDefinition],
        directory: Path | None,
        source: str,
        defaults: ServerDefaults,
    ) -> None:
        if directory is None or not directory.is_dir():
            return
        for path in sorted(directory.glob("*.json")):
            agent = load_agent_file(path, source, default_backend=defaults.backend)
            found[agent.name] = agent


def load_agent_file(
    path: Path,
    source: str,
    *,
    default_backend: str | None = None,
) -> AgentDefinition:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Agent file {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Agent file {path} must contain a JSON object")
    return parse_agent_data(
        data,
        source=source,
        label=str(path),
        default_backend=default_backend,
    )


def parse_agent_data(
    data: Mapping[str, Any],
    *,
    source: str,
    label: str,
    default_backend: str | None = None,
) -> AgentDefinition:
    name = _optional_str(data.get("name"), f"{label} name")
    if not name:
        raise ValueError(f"Agent file {label} is missing a name")
    _reject_untrusted_grokbot_config(data, source=source, label=label)

    extends = _optional_str(data.get("extends"), f"{label} extends") if "extends" in data else None
    append_instructions = (
        _optional_str(data.get("append_instructions"), f"{label} append_instructions")
        if "append_instructions" in data
        else None
    )

    backend = None
    if "backend" in data and data.get("backend"):
        backend = _optional_str(data.get("backend"), f"{label} backend")
        if source == "repo" and backend == GROKBOT_BACKEND:
            raise ValueError(
                f"Agent file {label} cannot use backend {GROKBOT_BACKEND!r}; "
                "Grok Bot agents are loaded only from user-level configuration"
            )
        _validate_backend(backend, source=source, label=label)
    elif source != BUILTIN_SOURCE and not extends and default_backend is None:
        raise ValueError(f"Agent file {label} is missing a backend")

    network = data["network"] if "network" in data else None
    if network is not None and not isinstance(network, bool):
        raise ValueError(f"Agent file {label} network must be a boolean")
    timeout = data["timeout_seconds"] if "timeout_seconds" in data else None
    if timeout is not None:
        timeout = _positive_int(timeout, f"{label} timeout_seconds")

    model = _optional_str(data.get("model"), f"{label} model")
    effort = _optional_str(data.get("effort"), f"{label} effort")
    instructions = _optional_str(data.get("instructions"), f"{label} instructions")

    webhook_url = None
    webhook_headers: tuple[tuple[str, str], ...] = ()
    webhook_secret = None
    if backend == GROKBOT_BACKEND:
        model = None
        effort = None
        network = None
        if source != "global":
            raise ValueError(
                f"Agent file {label} cannot use backend {GROKBOT_BACKEND!r}; "
                "Grok Bot agents are loaded only from user-level configuration"
            )
        webhook_url, webhook_headers, webhook_secret = _parse_grokbot_webhook(data, label)

    origin = BUILTIN_SOURCE if source == BUILTIN_SOURCE or extends else source
    return AgentDefinition(
        name=name,
        backend=backend,
        model=model,
        effort=effort,
        network=network,
        instructions=instructions,
        timeout_seconds=timeout,
        source=source,
        origin=origin,
        extends=extends,
        append_instructions=append_instructions,
        webhook_url=webhook_url,
        webhook_headers=webhook_headers,
        webhook_secret=webhook_secret,
    )


def resolve_extends(
    agent: AgentDefinition,
    builtins: Mapping[str, AgentDefinition],
) -> AgentDefinition:
    """Apply single-level inheritance from a built-in template."""

    if not agent.extends:
        if agent.append_instructions:
            return replace(
                agent,
                instructions=_merge_instructions(
                    agent.instructions, None, agent.append_instructions
                ),
                append_instructions=None,
            )
        return agent

    # A user or repo file may share a built-in name and extend that template.
    # That is inheritance, not a cycle. Cycle checks walk only the template chain.
    parent = _resolve_builtin_parent(agent.extends, builtins, trail=())
    instructions = parent.instructions if agent.instructions is None else agent.instructions
    instructions = _merge_instructions(instructions, None, agent.append_instructions)
    backend = agent.backend if agent.backend is not None else parent.backend
    model = agent.model if agent.model is not None else parent.model
    effort = agent.effort if agent.effort is not None else parent.effort
    network = agent.network if agent.network is not None else parent.network
    timeout = (
        agent.timeout_seconds if agent.timeout_seconds is not None else parent.timeout_seconds
    )
    if backend == GROKBOT_BACKEND:
        model = None
        effort = None
        network = None
    webhook_url = agent.webhook_url if backend == GROKBOT_BACKEND else None
    webhook_headers = agent.webhook_headers if backend == GROKBOT_BACKEND else ()
    webhook_secret = agent.webhook_secret if backend == GROKBOT_BACKEND else None
    return AgentDefinition(
        name=agent.name,
        backend=backend,
        model=model,
        effort=effort,
        network=network,
        instructions=instructions,
        timeout_seconds=timeout,
        source=agent.source,
        origin=BUILTIN_SOURCE,
        extends=agent.extends,
        append_instructions=None,
        webhook_url=webhook_url,
        webhook_headers=webhook_headers,
        webhook_secret=webhook_secret,
    )


def apply_agent_defaults(agent: AgentDefinition, defaults: ServerDefaults) -> AgentDefinition:
    backend = agent.backend if agent.backend is not None else defaults.backend
    network = agent.network
    timeout = agent.timeout_seconds
    if backend == GROKBOT_BACKEND:
        return replace(
            agent,
            backend=backend,
            model=None,
            effort=None,
            network=None,
        )
    return replace(
        agent,
        backend=backend,
        network=network,
        timeout_seconds=timeout,
        webhook_url=None,
        webhook_headers=(),
        webhook_secret=None,
    )


def resolve_seat(
    spec: Any,
    agents: Mapping[str, AgentDefinition],
    defaults: ServerDefaults | None = None,
) -> SeatDraft:
    """Resolve one seat. Per-call values beat the named agent, which beats defaults."""

    server = defaults or ServerDefaults(
        backend=None,
        network=DEFAULT_NETWORK,
        timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
    )
    if isinstance(spec, str):
        return _resolve_string(spec.strip(), agents, server)
    if isinstance(spec, dict):
        return _resolve_mapping(spec, agents, server)
    raise ValueError("Each seat must be a string or an object")


def _resolve_builtin_parent(
    name: str,
    builtins: Mapping[str, AgentDefinition],
    *,
    trail: tuple[str, ...],
) -> AgentDefinition:
    if name in trail:
        cycle = " -> ".join((*trail, name))
        raise ValueError(f"Agent extends cycle detected: {cycle}")
    parent = builtins.get(name)
    if parent is None:
        raise ValueError(f"Unknown parent template {name!r}")
    if parent.extends:
        return _resolve_builtin_parent(parent.extends, builtins, trail=(*trail, name))
    return parent


def _resolve_string(
    name: str,
    agents: Mapping[str, AgentDefinition],
    defaults: ServerDefaults,
) -> SeatDraft:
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
            network=defaults.network,
            instructions=None,
            timeout_seconds=defaults.timeout_seconds,
        )
    agent = agents.get(name)
    if agent is None:
        raise ValueError(f"Unknown agent '{name}'")
    return _from_agent(agent, name=agent.name, kind="agent", overrides={}, defaults=defaults)


def _resolve_mapping(
    spec: Mapping[str, Any],
    agents: Mapping[str, AgentDefinition],
    defaults: ServerDefaults,
) -> SeatDraft:
    _reject_untrusted_grokbot_config(spec, source="call", label="seat")
    if spec.get("backend") == GROKBOT_BACKEND:
        raise ValueError(
            "Per-call overrides cannot set backend 'grokbot'; "
            "Grok Bot agents are loaded only from user-level configuration"
        )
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
            defaults=defaults,
        )
    name = explicit_name or kind
    backend = None if kind == "human" else _optional_backend(spec.get("backend"), "seat backend")
    if kind == "agent" and backend is None:
        backend = defaults.backend
    if kind == "agent" and backend is None:
        raise ValueError(f"Agent seat '{name}' needs a backend")
    instructions = _picked_str(spec, "instructions", None)
    instructions = _merge_instructions(
        instructions,
        None,
        _optional_str(spec.get("append_instructions"), "seat append_instructions")
        if "append_instructions" in spec
        else None,
    )
    return SeatDraft(
        name=name,
        kind=kind,
        agent_name=None,
        backend=backend,
        model=_picked_str(spec, "model", None),
        effort=_picked_str(spec, "effort", None),
        network=_picked_network(spec, None, defaults),
        instructions=instructions,
        timeout_seconds=_picked_timeout(spec, None, defaults),
    )


def _from_agent(
    agent: AgentDefinition,
    *,
    name: str,
    kind: str,
    overrides: Mapping[str, Any],
    defaults: ServerDefaults,
) -> SeatDraft:
    if kind not in KINDS:
        raise ValueError(f"Unsupported seat kind {kind!r}")
    backend = agent.backend
    if kind == "human":
        backend = None
    elif "backend" in overrides and overrides.get("backend") is not None:
        backend = _optional_backend(overrides.get("backend"), "seat backend")
    if kind == "agent" and not backend:
        backend = defaults.backend
    if kind == "agent" and not backend:
        raise ValueError(f"Agent seat '{name}' needs a backend")
    instructions = _picked_str(overrides, "instructions", agent.instructions)
    if "append_instructions" in overrides and overrides.get("append_instructions") is not None:
        instructions = _merge_instructions(
            instructions,
            None,
            _optional_str(overrides.get("append_instructions"), "seat append_instructions"),
        )
    model = _picked_str(overrides, "model", agent.model)
    effort = _picked_str(overrides, "effort", agent.effort)
    network_fallback = agent.network
    if backend == GROKBOT_BACKEND:
        model = None
        effort = None
        network_fallback = None
    return SeatDraft(
        name=name,
        kind=kind,
        agent_name=agent.name,
        backend=backend,
        model=model,
        effort=effort,
        network=_picked_network(overrides, network_fallback, defaults),
        instructions=instructions,
        timeout_seconds=_picked_timeout(overrides, agent.timeout_seconds, defaults),
    )


def _validate_backend(backend: str | None, *, source: str, label: str) -> None:
    if backend is None:
        return
    allowed = USER_BACKENDS if source == "global" else BACKENDS
    if source == BUILTIN_SOURCE:
        raise ValueError(f"Built-in persona {label} must not hardcode a backend or model")
    if backend not in allowed:
        raise ValueError(f"Agent file {label} has unsupported backend {backend!r}")


def _parse_grokbot_webhook(
    data: Mapping[str, Any],
    label: str,
) -> tuple[str, tuple[tuple[str, str], ...], str | None]:
    raw_url = data.get("webhook_url", data.get("webhook"))
    webhook_url = _optional_str(raw_url, f"{label} webhook_url")
    if not webhook_url:
        raise ValueError(f"Agent file {label} is missing a webhook_url")
    headers: dict[str, str] = {}
    raw_headers = data.get("headers")
    if raw_headers is not None:
        if not isinstance(raw_headers, dict):
            raise ValueError(f"Agent file {label} headers must be an object")
        for key, value in raw_headers.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"Agent file {label} headers must use string names")
            if not isinstance(value, str):
                raise ValueError(f"Agent file {label} header {key!r} must be a string")
            headers[key.strip()] = value
    auth_header = None
    for field in ("auth_header", "authorization", "auth"):
        if field in data and data.get(field) is not None:
            auth_header = _optional_str(data.get(field), f"{label} {field}")
            break
    if auth_header:
        headers.setdefault("Authorization", auth_header)
    secret = None
    for field in ("secret", "token", "api_key"):
        if field in data and data.get(field) is not None:
            secret = _optional_str(data.get(field), f"{label} {field}")
            break
    return webhook_url, tuple(headers.items()), secret


def _reject_untrusted_grokbot_config(
    data: Mapping[str, Any],
    *,
    source: str,
    label: str,
) -> None:
    if source == "global":
        return
    present = sorted(field for field in GROKBOT_CONFIG_FIELDS if field in data)
    if present:
        where = "per-call overrides" if source == "call" else f"agent file {label}"
        raise ValueError(
            f"{where} cannot include Grok Bot webhook configuration"
        )


def _merge_instructions(
    base: str | None,
    replace_with: str | None,
    append: str | None,
) -> str | None:
    text = replace_with if replace_with is not None else base
    if not append:
        return text
    if text:
        return f"{text.rstrip()}\n\n{append}"
    return append


def _picked_str(overrides: Mapping[str, Any], field: str, fallback: str | None) -> str | None:
    if field in overrides and overrides[field] is not None:
        return _optional_str(overrides[field], f"seat {field}")
    return fallback


def _picked_network(
    overrides: Mapping[str, Any],
    fallback: bool | None,
    defaults: ServerDefaults,
) -> bool:
    if "network" in overrides and overrides["network"] is not None:
        value = overrides["network"]
        if not isinstance(value, bool):
            raise ValueError("Seat network must be a boolean")
        return value
    if fallback is not None:
        return fallback
    return defaults.network


def _picked_timeout(
    overrides: Mapping[str, Any],
    fallback: int | None,
    defaults: ServerDefaults,
) -> int:
    if "timeout_seconds" in overrides and overrides["timeout_seconds"] is not None:
        return _positive_int(overrides["timeout_seconds"], "seat timeout_seconds")
    if fallback is not None:
        return fallback
    return defaults.timeout_seconds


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


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True
