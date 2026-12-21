"""Server defaults loaded from the user config file and the environment.

``SYMPOSIA_DEFAULT_BACKEND`` wins over ``~/.symposia/config.json``. When
neither sets a backend, seats keep the existing requirement that an agent
definition or a per-call override must name one.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from symposia.models import BACKENDS, DEFAULT_NETWORK, DEFAULT_TIMEOUT_SECONDS

DEFAULT_BACKEND_ENV = "SYMPOSIA_DEFAULT_BACKEND"
CONFIG_FILENAME = "config.json"


@dataclass(frozen=True, slots=True)
class ServerDefaults:
    backend: str | None
    network: bool
    timeout_seconds: int

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "network": self.network,
            "timeout_seconds": self.timeout_seconds,
        }
        if self.backend is not None:
            payload["backend"] = self.backend
        return payload


def default_config_path() -> Path:
    return Path.home() / ".symposia" / CONFIG_FILENAME


def load_server_defaults(
    config_path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    read_file: bool = True,
    read_env: bool = True,
) -> ServerDefaults:
    """Return server defaults. Environment backend wins over the config file."""

    backend: str | None = None
    network = DEFAULT_NETWORK
    timeout_seconds = DEFAULT_TIMEOUT_SECONDS

    path = Path(config_path) if config_path is not None else None
    if read_file and path is not None and path.is_file():
        data = _read_config(path)
        if "default_backend" in data and data["default_backend"] is not None:
            backend = _require_cli_backend(data["default_backend"], f"{path} default_backend")
        if "network" in data and data["network"] is not None:
            network = _require_bool(data["network"], f"{path} network")
        if "timeout_seconds" in data and data["timeout_seconds"] is not None:
            timeout_seconds = _require_positive_int(
                data["timeout_seconds"], f"{path} timeout_seconds"
            )

    env = os.environ if environ is None else environ
    if read_env:
        raw = env.get(DEFAULT_BACKEND_ENV)
        if raw is not None and str(raw).strip():
            backend = _require_cli_backend(str(raw).strip(), DEFAULT_BACKEND_ENV)

    return ServerDefaults(backend=backend, network=network, timeout_seconds=timeout_seconds)


def _read_config(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Server config {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Server config {path} must contain a JSON object")
    return data


def _require_cli_backend(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a backend name")
    backend = value.strip()
    if backend not in BACKENDS:
        raise ValueError(f"{label} has unsupported backend {backend!r}")
    return backend


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean")
    return value


def _require_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value
