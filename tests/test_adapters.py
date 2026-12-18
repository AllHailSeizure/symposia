"""Codex and Grok Build CLI adapters."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from symposium.adapters.base import BackendError, ExecutionRequest
from symposium.adapters.codex import CodexAdapter, parse_codex_jsonl
from symposium.adapters.cursor import (
    CursorAdapter,
    format_cursor_model,
    parse_chat_id,
    parse_cursor_json,
    resolve_cursor_binary,
)
from symposium.adapters.runner import CommandResult, SubprocessRunner
from tests.support import FakeRunner


def _request(**extra: object) -> ExecutionRequest:
    payload: dict[str, object] = {
        "prompt": "New messages:\nAda (human): MARKER-NEW\n\nRespond as skeptic.",
        "fresh_prompt": (
            "You are skeptic in a symposium.\n"
            "Topic: design review\n\n"
            "Standing instructions:\nChallenge assumptions.\n\n"
            "Full transcript so far:\nAda (human): MARKER-OLD\nAda (human): MARKER-NEW\n\n"
            "Respond as skeptic."
        ),
        "session_id": None,
        "model": "gpt-5.3-codex",
        "effort": "high",
        "network": False,
        "timeout_seconds": 42,
    }
    payload.update(extra)
    return ExecutionRequest(**payload)  # type: ignore[arg-type]


def _codex_stdout(thread_id: str, text: str) -> str:
    events = [
        {"type": "thread.started", "thread_id": thread_id},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {"id": "item_0", "type": "agent_message", "text": text},
        },
        {"type": "turn.completed"},
    ]
    return "\n".join(json.dumps(event) for event in events)


def _ok(stdout: str, returncode: int = 0, stderr: str = "") -> CommandResult:
    return CommandResult(returncode=returncode, stdout=stdout, stderr=stderr)


def test_parse_codex_jsonl_uses_final_agent_message() -> None:
    stdout = "\n".join(
        [
            "not json",
            json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "item_0", "type": "agent_message", "text": "First"},
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "item_1", "type": "agent_message", "text": "Final answer"},
                }
            ),
        ]
    )
    session_id, text = parse_codex_jsonl(stdout)
    assert session_id == "thread-1"
    assert text == "Final answer"
    with pytest.raises(BackendError, match="expired"):
        parse_codex_jsonl(
            json.dumps({"type": "turn.failed", "error": {"message": "expired session"}})
        )


def test_codex_fresh_command_network_off_and_on() -> None:
    runner = FakeRunner([_ok(_codex_stdout("sess-1", "Hello from codex"))])
    adapter = CodexAdapter(runner=runner, binary="codex")

    async def _run(network: bool) -> None:
        runner.outputs[:] = [_ok(_codex_stdout("sess-1", "Hello from codex"))]
        runner.calls.clear()
        result = await adapter.execute(_request(network=network, session_id=None))
        assert result.session_id == "sess-1"
        assert result.text == "Hello from codex"
        assert result.fell_back is False
        call = runner.calls[0]
        args = call["args"]
        assert isinstance(args, list)
        cwd = str(call["cwd"])
        assert args[:6] == ["codex", "exec", "--json", "--skip-git-repo-check", "-C", cwd]
        assert args[args.index("--model") + 1] == "gpt-5.3-codex"
        assert "model_reasoning_effort=high" in args
        assert args[-1] == "-"
        assert call["stdin"] == _request().fresh_prompt
        assert call["timeout"] == 42
        assert call["empty"] is True
        assert "symposium-codex-" in cwd
        if network:
            assert 'sandbox_mode="workspace-write"' in args
            assert "sandbox_workspace_write.network_access=true" in args
            assert 'web_search="live"' in args
            assert 'sandbox_mode="read-only"' not in args
            assert 'web_search="disabled"' not in args
        else:
            assert 'sandbox_mode="read-only"' in args
            assert 'web_search="disabled"' in args
            assert "sandbox_workspace_write.network_access=true" not in args
            assert 'web_search="live"' not in args

    import asyncio

    asyncio.run(_run(False))
    asyncio.run(_run(True))


@pytest.mark.asyncio
async def test_codex_resume_sends_delta_and_falls_back_to_full_transcript() -> None:
    request = _request(session_id="sess-old")
    runner = FakeRunner(
        [
            _ok("", returncode=1, stderr="session expired"),
            _ok(_codex_stdout("sess-new", "Fresh reply")),
        ]
    )
    adapter = CodexAdapter(runner=runner, binary="codex")
    result = await adapter.execute(request)
    assert result.fell_back is True
    assert result.session_id == "sess-new"
    assert result.text == "Fresh reply"
    resume, fresh = runner.calls
    resume_args = resume["args"]
    assert isinstance(resume_args, list)
    assert resume_args[:5] == ["codex", "exec", "resume", "sess-old", "--json"]
    assert resume_args[-1] == "-"
    assert "sandbox_mode" not in " ".join(resume_args)
    assert "-C" not in resume_args
    assert resume["stdin"] == request.prompt
    assert "MARKER-NEW" in str(resume["stdin"])
    assert "Standing instructions" not in str(resume["stdin"])
    assert "MARKER-OLD" not in str(resume["stdin"])
    fresh_args = fresh["args"]
    assert isinstance(fresh_args, list)
    assert fresh_args[1:3] == ["exec", "--json"]
    assert "resume" not in fresh_args
    assert fresh["stdin"] == request.fresh_prompt
    assert "Standing instructions" in str(fresh["stdin"])
    assert "MARKER-OLD" in str(fresh["stdin"])
    assert "design review" in str(fresh["stdin"])
    assert resume["empty"] is True
    assert fresh["empty"] is True


@pytest.mark.asyncio
async def test_codex_fresh_failure_does_not_retry() -> None:
    runner = FakeRunner([_ok(_codex_stdout("sess-1", "   "))])
    adapter = CodexAdapter(runner=runner, binary="codex")
    with pytest.raises(BackendError, match="no assistant text"):
        await adapter.execute(_request())
    assert len(runner.calls) == 1


def test_cursor_model_effort_formatting() -> None:
    assert format_cursor_model("gpt", "high") == "gpt[effort=high]"
    assert format_cursor_model("gpt[effort=low]", "high") == "gpt[effort=low]"
    assert format_cursor_model("gpt", None) == "gpt"
    assert format_cursor_model(None, "high") is None


def test_cursor_binary_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("symposium.adapters.cursor.shutil.which", lambda name: "/bin/cursor-agent" if name == "cursor-agent" else None)
    assert resolve_cursor_binary() == "cursor-agent"

    monkeypatch.setattr("symposium.adapters.cursor.shutil.which", lambda name: "/bin/agent" if name == "agent" else None)
    assert resolve_cursor_binary() == "agent"

    monkeypatch.setattr("symposium.adapters.cursor.shutil.which", lambda name: None)
    assert resolve_cursor_binary() == "cursor-agent"


def test_parse_cursor_payloads() -> None:
    assert parse_chat_id("  chat-123 \n") == "chat-123"
    assert parse_chat_id(json.dumps({"chatId": "chat-json"})) == "chat-json"
    payload = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "Hello from cursor",
        "session_id": "abc",
    }
    assert parse_cursor_json(json.dumps(payload)) == "Hello from cursor"
    assert parse_cursor_json("log line\n" + json.dumps(payload)) == "Hello from cursor"
    with pytest.raises(BackendError):
        parse_cursor_json(json.dumps({"is_error": True, "result": "nope"}))


@pytest.mark.asyncio
async def test_cursor_first_turn_network_and_bracketed_effort() -> None:
    runner = FakeRunner(
        [
            _ok("chat-1\n"),
            _ok(json.dumps({"type": "result", "is_error": False, "result": "Cursor says hi"})),
        ]
    )
    adapter = CursorAdapter(runner=runner, binary="cursor-agent")
    request = _request(model="composer-2", effort="high", network=False)
    result = await adapter.execute(request)
    assert result.session_id == "chat-1"
    assert result.text == "Cursor says hi"
    assert result.fell_back is False
    create, run = runner.calls
    assert create["args"] == ["cursor-agent", "create-chat"]
    assert create["stdin"] is None
    assert create["empty"] is True
    args = run["args"]
    assert isinstance(args, list)
    cwd = str(run["cwd"])
    assert args[:8] == [
        "cursor-agent",
        "-p",
        "--output-format",
        "json",
        "--workspace",
        cwd,
        "--resume",
        "chat-1",
    ]
    assert args[args.index("--sandbox") + 1] == "enabled"
    assert "--network" not in args
    assert args[args.index("--model") + 1] == "composer-2[effort=high]"
    assert args[-1] == request.fresh_prompt
    assert run["stdin"] is None
    assert run["empty"] is True
    assert run["timeout"] == 42

    runner.outputs[:] = [
        _ok(json.dumps({"id": "chat-2"})),
        _ok(json.dumps({"result": "online"})),
    ]
    runner.calls.clear()
    online = await adapter.execute(_request(model="composer-2", effort="high", network=True))
    assert online.session_id == "chat-2"
    online_args = runner.calls[1]["args"]
    assert isinstance(online_args, list)
    assert "--network" in online_args
    assert online_args[online_args.index("--sandbox") + 1] == "enabled"


@pytest.mark.asyncio
async def test_cursor_resume_delta_and_fallback() -> None:
    request = _request(session_id="chat-old", model="composer-2[effort=low]", effort="high", network=True)
    runner = FakeRunner(
        [
            _ok("", returncode=1, stderr="missing chat"),
            _ok("chat-new"),
            _ok(json.dumps({"result": "recovered"})),
        ]
    )
    adapter = CursorAdapter(runner=runner, binary="my-agent")
    result = await adapter.execute(request)
    assert result.fell_back is True
    assert result.session_id == "chat-new"
    assert result.text == "recovered"
    resume, create, fresh = runner.calls
    resume_args = resume["args"]
    assert isinstance(resume_args, list)
    assert resume_args[0] == "my-agent"
    assert "--resume" in resume_args
    assert resume_args[resume_args.index("--resume") + 1] == "chat-old"
    assert resume_args[resume_args.index("--model") + 1] == "composer-2[effort=low]"
    assert resume_args[-1] == request.prompt
    assert "MARKER-NEW" in str(resume["stdin"] if resume["stdin"] else resume_args[-1])
    assert "Standing instructions" not in resume_args[-1]
    assert "MARKER-OLD" not in resume_args[-1]
    assert "--network" in resume_args
    assert create["args"] == ["my-agent", "create-chat"]
    fresh_args = fresh["args"]
    assert isinstance(fresh_args, list)
    assert fresh_args[fresh_args.index("--resume") + 1] == "chat-new"
    assert fresh_args[-1] == request.fresh_prompt
    assert "Standing instructions" in fresh_args[-1]
    assert "MARKER-OLD" in fresh_args[-1]
    assert all(call["empty"] is True for call in runner.calls)


@pytest.mark.asyncio
async def test_cursor_first_turn_failure_does_not_mint_another_chat() -> None:
    runner = FakeRunner(
        [
            _ok("chat-1"),
            _ok("", returncode=1, stderr="boom"),
        ]
    )
    adapter = CursorAdapter(runner=runner, binary="cursor-agent")
    with pytest.raises(BackendError, match="boom"):
        await adapter.execute(_request())
    assert len(runner.calls) == 2
    assert runner.calls[0]["args"] == ["cursor-agent", "create-chat"]


@pytest.mark.asyncio
async def test_subprocess_runner_captures_stdio(tmp_path: Path) -> None:
    runner = SubprocessRunner()
    result = await runner.run(
        ["python3", "-c", "import sys; print(sys.stdin.read().upper())"],
        cwd=str(tmp_path),
        stdin="ping",
        timeout=5,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "PING"
    with pytest.raises(BackendError, match="timed out"):
        await runner.run(
            ["python3", "-c", "import time; time.sleep(5)"],
            cwd=str(tmp_path),
            stdin=None,
            timeout=0.3,
        )
