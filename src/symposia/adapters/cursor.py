"""Grok Build CLI adapter (``cursor-agent``, falling back to ``agent``).

A new seat mints a chat id with ``create-chat``, then runs::

    cursor-agent -p --output-format json --workspace <temp>
        --resume <chatId> [--model <model[effort=high]>] <prompt>

Later turns reuse ``--resume``. When both a model and an effort are set, and
the model string does not already contain ``[``, the model argument is
``{model}[effort={effort}]``. A failed resume mints a new chat and seeds it
with the full prompt.
"""

from __future__ import annotations

import json
import shutil
from typing import Any

from symposia.adapters.base import BackendError, ExecutionRequest, ExecutionResult
from symposia.adapters.runner import CommandLineLimitError, CommandResult, SubprocessRunner
from symposia.adapters.scratch import isolated_scratch_directory


class CursorAdapter:
    name = "cursor"

    def __init__(self, runner: Any | None = None, binary: str | None = None) -> None:
        self.runner = runner or SubprocessRunner()
        self.binary = binary or resolve_cursor_binary()

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        if request.session_id:
            try:
                text = await self._invoke(request, request.session_id, request.prompt)
            except CommandLineLimitError:
                # A failed process launch cannot be repaired by opening a new session.
                raise
            except BackendError:
                return await self._start_fresh(request, fell_back=True)
            return ExecutionResult(session_id=request.session_id, text=text, fell_back=False)
        return await self._start_fresh(request, fell_back=False)

    async def _start_fresh(self, request: ExecutionRequest, *, fell_back: bool) -> ExecutionResult:
        chat_id = await self._create_chat(request.timeout_seconds)
        text = await self._invoke(request, chat_id, request.fresh_prompt)
        return ExecutionResult(session_id=chat_id, text=text, fell_back=fell_back)

    async def _create_chat(self, timeout: float) -> str:
        with isolated_scratch_directory("symposia-cursor-") as cwd:
            result = await self.runner.run(
                [self.binary, "create-chat"],
                cwd=cwd,
                stdin=None,
                timeout=timeout,
            )
        _ensure_ok(result, "cursor-agent create-chat")
        return parse_chat_id(result.stdout)

    async def _invoke(self, request: ExecutionRequest, chat_id: str, prompt: str) -> str:
        with isolated_scratch_directory("symposia-cursor-") as cwd:
            args = run_args(
                self.binary,
                cwd=cwd,
                chat_id=chat_id,
                model=request.model,
                effort=request.effort,
                network=request.network,
                prompt=prompt,
            )
            result = await self.runner.run(
                args,
                cwd=cwd,
                stdin=None,
                timeout=request.timeout_seconds,
            )
        _ensure_ok(result, "cursor-agent")
        return parse_cursor_json(result.stdout)


def resolve_cursor_binary() -> str:
    """Prefer ``cursor-agent``, then ``agent``, then the literal name."""

    for candidate in ("cursor-agent", "agent"):
        if shutil.which(candidate):
            return candidate
    return "cursor-agent"


def format_cursor_model(model: str | None, effort: str | None) -> str | None:
    if not model:
        return None
    if effort and "[" not in model:
        return f"{model}[effort={effort}]"
    return model


def run_args(
    binary: str,
    *,
    cwd: str,
    chat_id: str,
    model: str | None,
    effort: str | None,
    network: bool,
    prompt: str,
) -> list[str]:
    args = [
        binary,
        "-p",
        "--output-format",
        "json",
        "--workspace",
        cwd,
        "--resume",
        chat_id,
    ]
    if network:
        args.extend(["--sandbox", "enabled", "--network"])
    else:
        args.extend(["--sandbox", "enabled"])
    formatted = format_cursor_model(model, effort)
    if formatted:
        args.extend(["--model", formatted])
    args.append(prompt)
    return args


def parse_chat_id(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        raise BackendError("create-chat returned an empty chat id")
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BackendError("create-chat returned invalid JSON") from exc
        if isinstance(data, dict):
            for key in ("chatId", "chat_id", "id", "session_id"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        raise BackendError("create-chat JSON did not include a chat id")
    return text.splitlines()[0].strip()


def parse_cursor_json(stdout: str) -> str:
    data = _load_json_object(stdout)
    if not isinstance(data, dict):
        raise BackendError("Cursor returned non-object JSON")
    if data.get("is_error"):
        detail = data.get("result") or data.get("error") or "Cursor reported an error result"
        raise BackendError(str(detail)[:300])
    result = data.get("result")
    if isinstance(result, str) and result.strip():
        return result.strip()
    for key in ("text", "content"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise BackendError("Cursor returned no assistant text")


def _load_json_object(text: str) -> Any:
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(stripped[start : end + 1])
            except json.JSONDecodeError as exc:
                raise BackendError("Cursor returned invalid JSON") from exc
        raise BackendError("Cursor returned invalid JSON") from None


def _ensure_ok(result: CommandResult, label: str) -> None:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        tail = detail[-400:] if detail else "no error output"
        raise BackendError(f"{label} exited {result.returncode}: {tail}")
