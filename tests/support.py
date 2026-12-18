"""Shared fixtures for engine and server tests."""

from __future__ import annotations

import json
from pathlib import Path

from symposium.adapters.base import ExecutionRequest, ExecutionResult
from symposium.adapters.runner import CommandResult
from symposium.agents import AgentRegistry
from symposium.engine import SymposiumEngine
from symposium.storage import Storage


class FakeRunner:
    def __init__(self, outputs: list[CommandResult | Exception]) -> None:
        self.outputs = list(outputs)
        self.calls: list[dict[str, object]] = []

    async def run(
        self,
        args: list[str],
        *,
        cwd: str,
        stdin: str | None,
        timeout: float,
    ) -> CommandResult:
        self.calls.append(
            {
                "args": list(args),
                "cwd": cwd,
                "stdin": stdin,
                "timeout": timeout,
                "empty": list(Path(cwd).iterdir()) == [],
            }
        )
        if not self.outputs:
            raise AssertionError(f"unexpected command: {args}")
        item = self.outputs.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class ScriptedAdapter:
    """In-process backend that records prompts and returns a stable reply."""

    def __init__(self, name: str = "codex") -> None:
        self.name = name
        self.calls: list[ExecutionRequest] = []

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        self.calls.append(request)
        serial = len(self.calls)
        if request.session_id:
            session_id = request.session_id
        else:
            session_id = f"{self.name}-session-{serial}"
        speaker = _speaker(request.prompt)
        return ExecutionResult(
            session_id=session_id,
            text=f"{speaker} reply {serial}",
            fell_back=False,
        )


def make_engine(
    tmp_path: Path,
    adapters: dict[str, ScriptedAdapter] | None = None,
) -> tuple[SymposiumEngine, dict[str, ScriptedAdapter]]:
    if adapters is None:
        adapters = {"codex": ScriptedAdapter("codex"), "cursor": ScriptedAdapter("cursor")}
    registry = AgentRegistry(
        global_dir=tmp_path / "global-agents",
        repo_dir=tmp_path / "repo-agents",
        discover=False,
    )
    engine = SymposiumEngine(
        storage=Storage(tmp_path / "symposium.db"),
        registry=registry,
        adapters=adapters,
    )
    return engine, adapters


def write_agent(directory: Path, payload: dict[str, object], filename: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    name = filename or f"{payload['name']}.json"
    path = directory / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _speaker(prompt: str) -> str:
    marker = "Respond as "
    index = prompt.rfind(marker)
    if index < 0:
        return "agent"
    return prompt[index + len(marker) :].split(".", 1)[0].strip() or "agent"
