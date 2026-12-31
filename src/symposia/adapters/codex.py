"""Codex CLI adapter.

First turn::

    codex exec --json --skip-git-repo-check -C <temp> [--model M]
        [-c model_reasoning_effort=<effort>] <network config> -

Resume::

    codex exec resume <session> --json [--model M]
        [-c model_reasoning_effort=<effort>] -

The prompt is written to stdin. A failed resume starts a fresh session with
the full seed prompt.
"""

from __future__ import annotations

import json
from typing import Any

from symposia.adapters.base import BackendError, ExecutionRequest, ExecutionResult
from symposia.adapters.runner import CommandLineLimitError, CommandResult, SubprocessRunner
from symposia.adapters.scratch import isolated_scratch_directory


class CodexAdapter:
    name = "codex"

    def __init__(self, runner: Any | None = None, binary: str = "codex") -> None:
        self.runner = runner or SubprocessRunner()
        self.binary = binary

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        if request.session_id:
            try:
                session_id, text = await self._resume(request)
            except CommandLineLimitError:
                # A failed process launch cannot be repaired by opening a new session.
                raise
            except BackendError:
                session_id, text = await self._fresh(request)
                return ExecutionResult(session_id=session_id, text=text, fell_back=True)
            return ExecutionResult(
                session_id=session_id or request.session_id,
                text=text,
                fell_back=False,
            )
        session_id, text = await self._fresh(request)
        return ExecutionResult(session_id=session_id, text=text, fell_back=False)

    async def _fresh(self, request: ExecutionRequest) -> tuple[str, str]:
        with isolated_scratch_directory("symposia-codex-") as cwd:
            args = fresh_args(
                self.binary,
                cwd=cwd,
                model=request.model,
                effort=request.effort,
                network=request.network,
            )
            result = await self.runner.run(
                args,
                cwd=cwd,
                stdin=request.fresh_prompt,
                timeout=request.timeout_seconds,
            )
        _ensure_ok(result, "codex exec")
        session_id, text = parse_codex_jsonl(result.stdout)
        if not session_id:
            raise BackendError("Codex did not return a session id")
        if not text:
            raise BackendError("Codex returned no assistant text")
        return session_id, text

    async def _resume(self, request: ExecutionRequest) -> tuple[str | None, str]:
        if not request.session_id:
            raise BackendError("Codex resume requires a session id")
        with isolated_scratch_directory("symposia-codex-") as cwd:
            args = resume_args(
                self.binary,
                session_id=request.session_id,
                model=request.model,
                effort=request.effort,
            )
            result = await self.runner.run(
                args,
                cwd=cwd,
                stdin=request.prompt,
                timeout=request.timeout_seconds,
            )
        _ensure_ok(result, "codex exec resume")
        session_id, text = parse_codex_jsonl(result.stdout)
        if not text:
            raise BackendError("Codex resume returned no assistant text")
        return session_id, text


def fresh_args(
    binary: str,
    *,
    cwd: str,
    model: str | None,
    effort: str | None,
    network: bool,
) -> list[str]:
    args = [binary, "exec", "--json", "--skip-git-repo-check", "-C", cwd]
    args.extend(_model_args(model, effort))
    args.extend(network_args(network))
    args.append("-")
    return args


def resume_args(
    binary: str,
    *,
    session_id: str,
    model: str | None,
    effort: str | None,
) -> list[str]:
    args = [binary, "exec", "resume", session_id, "--json"]
    args.extend(_model_args(model, effort))
    args.append("-")
    return args


def network_args(network: bool) -> list[str]:
    if network:
        return [
            "-c",
            'sandbox_mode="workspace-write"',
            "-c",
            "sandbox_workspace_write.network_access=true",
            "-c",
            'web_search="live"',
        ]
    return [
        "-c",
        'sandbox_mode="read-only"',
        "-c",
        'web_search="disabled"',
    ]


def _model_args(model: str | None, effort: str | None) -> list[str]:
    args: list[str] = []
    if model:
        args.extend(["--model", model])
    if effort:
        args.extend(["-c", f"model_reasoning_effort={effort}"])
    return args


def parse_codex_jsonl(stdout: str) -> tuple[str | None, str]:
    """Pull the thread id and the final agent message out of JSONL events."""

    session_id: str | None = None
    texts: list[str] = []
    failed = False
    failure_message = "Codex turn failed"
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        found = _session_from_event(event)
        if found:
            session_id = found
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text") or item.get("content") or ""
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        if event.get("type") in {"agent_message", "message"}:
            text = event.get("text") or event.get("content") or ""
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        message = event.get("msg")
        if isinstance(message, dict) and message.get("type") in {"agent_message", "message"}:
            text = message.get("text") or message.get("message") or message.get("content") or ""
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        if event.get("type") == "turn.failed":
            failed = True
            failure_message = _failure_text(event.get("error")) or failure_message
    if failed:
        raise BackendError(failure_message[:300])
    return session_id, texts[-1] if texts else ""


def _session_from_event(event: dict[str, Any]) -> str | None:
    for key in ("thread_id", "session_id"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    message = event.get("msg")
    if isinstance(message, dict):
        for key in ("thread_id", "session_id"):
            value = message.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _failure_text(error: Any) -> str | None:
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        message = error.get("message") or error.get("text")
        if isinstance(message, str) and message.strip():
            return message.strip()
    return None


def _ensure_ok(result: CommandResult, label: str) -> None:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        tail = detail[-400:] if detail else "no error output"
        raise BackendError(f"{label} exited {result.returncode}: {tail}")
