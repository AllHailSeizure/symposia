"""Streamable HTTP MCP, Funnel hardening, and Grok Bot callbacks."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp import Client

from symposia.adapters.codex import CodexAdapter
from symposia.agents import AgentRegistry
from symposia.engine import SymposiaEngine
from symposia.http import ServeConfig, build_http_app, build_http_runtime
from symposia.security import digest_equals
from symposia.storage import TURN_TTL_SECONDS, Storage
from tests.support import FakeRunner, ScriptedAdapter, make_engine, write_agent
from tests.test_adapters import _codex_stdout, _ok

TOKEN = "test-bearer-token-value"
PUBLIC_URL = "http://127.0.0.1"


class BearerAuth(httpx2.Auth):
    def __init__(self, token: str) -> None:
        self.token = token

    def auth_flow(self, request: httpx2.Request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


class RecordingDispatcher:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.targets: list[Any] = []

    async def wake(self, payload: dict[str, Any], target: Any) -> None:
        self.payloads.append(payload)
        self.targets.append(target)


def _write_remote(directory: Path, name: str = "remote") -> str:
    write_agent(
        directory,
        {
            "name": name,
            "backend": "grokbot",
            "webhook_url": "https://example.invalid/hook",
            "headers": {"X-Test": "1"},
            "instructions": f"{name} instructions",
        },
    )
    return name


def _http_engine(
    tmp_path: Path,
    dispatcher: RecordingDispatcher,
    adapters: dict[str, Any] | None = None,
    *,
    allow_repo_agents: bool = False,
    repo_allowlist: tuple[Path, ...] = (),
) -> SymposiaEngine:
    registry = AgentRegistry(
        global_dir=tmp_path / "global-agents",
        repo_dir=tmp_path / "repo-agents",
        discover=False,
        allow_repo_agents=allow_repo_agents,
        repo_agent_allowlist=repo_allowlist,
    )
    if adapters is None:
        adapters = {"codex": ScriptedAdapter("codex"), "cursor": ScriptedAdapter("cursor")}
    return SymposiaEngine(
        storage=Storage(tmp_path / "symposia.db"),
        registry=registry,
        adapters=adapters,
        allow_grokbot=True,
        grokbot_dispatcher=dispatcher,
        public_url=PUBLIC_URL,
        persist_cli_failures=True,
    )


@contextlib.asynccontextmanager
async def serve_app(app: Any) -> AsyncIterator[str]:
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="error",
        lifespan="on",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    else:
        server.should_exit = True
        await task
        raise RuntimeError("HTTP server failed to start")
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def _config(tmp_path: Path, **extra: Any) -> ServeConfig:
    payload = {
        "host": "127.0.0.1",
        "port": 0,
        "public_url": PUBLIC_URL,
        "bearer_token": TOKEN,
        "db_path": tmp_path / "symposia.db",
        "global_agents_dir": tmp_path / "global-agents",
        "repo_agents_dir": tmp_path / "repo-agents",
        "wait_seconds": 2,
        "keepalive_seconds": 0.05,
        "auth_rate_limit": 3,
        "callback_rate_limit": 3,
    }
    payload.update(extra)
    return ServeConfig(**payload)


@pytest.mark.asyncio
async def test_http_mcp_bearer_auth_missing_wrong_and_valid(tmp_path: Path) -> None:
    dispatcher = RecordingDispatcher()
    engine = _http_engine(tmp_path, dispatcher)
    runtime = build_http_runtime(_config(tmp_path), engine=engine, dispatcher=dispatcher)
    app = build_http_app(runtime)
    source = inspect.getsource(digest_equals)
    assert "hmac.compare_digest" in source
    async with serve_app(app) as base:
        async with httpx2.AsyncClient() as client:
            missing = await client.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert missing.status_code == 401
            wrong = await client.post(
                f"{base}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": "Bearer wrong-token"},
            )
            assert wrong.status_code == 403
        async with Client(f"{base}/mcp", auth=BearerAuth(TOKEN), raise_exceptions=True) as mcp:
            listed = await mcp.list_tools()
            assert "advance_room" in {tool.name for tool in listed.tools}


@pytest.mark.asyncio
async def test_body_cap_and_rate_limits(tmp_path: Path) -> None:
    dispatcher = RecordingDispatcher()
    engine = _http_engine(tmp_path, dispatcher)
    runtime = build_http_runtime(
        _config(tmp_path, auth_rate_limit=2, callback_rate_limit=2),
        engine=engine,
        dispatcher=dispatcher,
    )
    app = build_http_app(runtime)
    async with serve_app(app) as base:
        async with httpx2.AsyncClient() as client:
            oversized = await client.post(
                f"{base}/mcp",
                content=b"x" * (1024 * 1024 + 1),
                headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
            )
            assert oversized.status_code == 413
            first = await client.post(f"{base}/mcp", json={})
            second = await client.post(f"{base}/mcp", json={})
            third = await client.post(f"{base}/mcp", json={})
            assert first.status_code == 401
            assert second.status_code == 401
            assert third.status_code == 429
            callback_headers = {"Content-Type": "application/json"}
            url = f"{base}/callbacks/grokbot/room/seat/turn"
            statuses = []
            for _ in range(3):
                response = await client.post(url, json={"content": "hi"}, headers=callback_headers)
                statuses.append(response.status_code)
            assert statuses[-1] == 429
            assert 401 in statuses


@pytest.mark.asyncio
async def test_serve_disables_repo_agents_unless_allowlisted(tmp_path: Path) -> None:
    write_agent(
        tmp_path / "repo-agents",
        {"name": "local-reviewer", "backend": "codex", "instructions": "repo"},
    )
    write_agent(
        tmp_path / "global-agents",
        {
            "name": "remote",
            "backend": "grokbot",
            "webhook_url": "https://example.invalid/hook",
            "instructions": "remote",
        },
    )
    blocked = build_http_runtime(_config(tmp_path))
    loaded = blocked.engine.registry.load()
    assert "local-reviewer" not in loaded
    assert loaded["remote"].backend == "grokbot"
    assert loaded["remote"].webhook_url == "https://example.invalid/hook"
    allowed = build_http_runtime(
        _config(tmp_path, repo_agent_allowlist=(tmp_path / "repo-agents",))
    )
    assert "local-reviewer" in allowed.engine.registry.load()

    write_agent(
        tmp_path / "repo-agents",
        {
            "name": "repo-remote",
            "backend": "grokbot",
            "webhook_url": "https://example.invalid/repo-hook",
        },
    )
    with pytest.raises(ValueError, match="user-level configuration|Grok Bot webhook"):
        allowed.engine.registry.load()


@pytest.mark.asyncio
async def test_grokbot_webhook_payload_and_callback_lifecycle(tmp_path: Path) -> None:
    dispatcher = RecordingDispatcher()
    engine = _http_engine(tmp_path, dispatcher)
    remote = _write_remote(tmp_path / "global-agents")
    runtime = build_http_runtime(
        _config(tmp_path, callback_rate_limit=20),
        engine=engine,
        dispatcher=dispatcher,
    )
    app = build_http_app(runtime)
    async with serve_app(app) as base:
        async with Client(f"{base}/mcp", auth=BearerAuth(TOKEN), raise_exceptions=True) as mcp:
            created = await mcp.call_tool(
                "create_room",
                {"topic": "Wake remote", "rule": "rounds", "seats": [remote], "rounds_mode": "parallel"},
            )
            room_id = created.structured_content["room_id"]
            waiting = await mcp.call_tool("advance_room", {"room_id": room_id, "wait_seconds": 0})
            assert waiting.structured_content["status"] == "waiting_for_agent"
            assert dispatcher.payloads
            payload = dispatcher.payloads[0]
            for field in (
                "room_id",
                "turn_id",
                "callback_url",
                "reply_token",
                "topic",
                "instructions",
                "delta",
                "recent_context",
            ):
                assert field in payload
            assert payload["room_id"] == room_id
            assert payload["topic"] == "Wake remote"
            assert payload["instructions"] == "remote instructions"
            assert payload["callback_url"].startswith(PUBLIC_URL)
            assert payload["reply_token"]
            turn = engine.storage.list_pending_turns(room_id)[0]
            assert turn.expires_at
            ttl_delta = TURN_TTL_SECONDS
            assert ttl_delta == 20 * 60

            async with httpx2.AsyncClient() as client:
                missing = await client.post(
                    payload["callback_url"].replace(PUBLIC_URL, base),
                    json={"content": "hello"},
                )
                assert missing.status_code == 401
                bad = await client.post(
                    payload["callback_url"].replace(PUBLIC_URL, base),
                    json={"reply_token": "nope", "content": "hello"},
                )
                assert bad.status_code == 403
                ok = await client.post(
                    payload["callback_url"].replace(PUBLIC_URL, base),
                    json={"reply_token": payload["reply_token"], "content": "remote reply"},
                )
                assert ok.status_code in {200, 202}
                replay = await client.post(
                    payload["callback_url"].replace(PUBLIC_URL, base),
                    json={"reply_token": payload["reply_token"], "content": "again"},
                )
                assert replay.status_code == 409

            view = await mcp.call_tool("read_room", {"room_id": room_id})
            senders = [message["sender"] for message in view.structured_content["messages"]]
            assert "remote" in senders


@pytest.mark.asyncio
async def test_turn_based_http_callbacks_stop_after_one_lap(tmp_path: Path) -> None:
    dispatcher = RecordingDispatcher()
    engine = _http_engine(tmp_path, dispatcher)
    names = [_write_remote(tmp_path / "global-agents", name) for name in ("a", "b")]
    runtime = build_http_runtime(
        _config(tmp_path, callback_rate_limit=20),
        engine=engine,
        dispatcher=dispatcher,
    )
    async with serve_app(build_http_app(runtime)) as base:
        async with Client(f"{base}/mcp", auth=BearerAuth(TOKEN), raise_exceptions=True) as mcp:
            created = await mcp.call_tool(
                "create_room",
                {"topic": "One lap", "rule": "turn-based", "seats": names},
            )
            room_id = created.structured_content["room_id"]
            await mcp.call_tool("advance_room", {"room_id": room_id, "wait_seconds": 0})
            async with httpx2.AsyncClient() as client:
                for index in range(2):
                    for _ in range(100):
                        if len(dispatcher.payloads) > index:
                            break
                        await asyncio.sleep(0.02)
                    assert len(dispatcher.payloads) == index + 1
                    payload = dispatcher.payloads[index]
                    reply = await client.post(
                        payload["callback_url"].replace(PUBLIC_URL, base),
                        json={"reply_token": payload["reply_token"], "content": "synthetic reply"},
                    )
                    assert reply.status_code == 202
            for _ in range(100):
                view = (await mcp.call_tool("read_room", {"room_id": room_id})).structured_content
                if view["room"]["status"] == "active" or len(dispatcher.payloads) > 2:
                    break
                await asyncio.sleep(0.02)
            assert view["room"]["status"] == "active"
            assert [message["sender"] for message in view["messages"]] == names
            assert len(dispatcher.payloads) == 2
            assert view["next_speaker"]["name"] == names[0]


@pytest.mark.asyncio
async def test_callback_expired_and_closed_return_conflict(tmp_path: Path) -> None:
    dispatcher = RecordingDispatcher()
    engine = _http_engine(tmp_path, dispatcher)
    engine.turn_ttl_seconds = 0.05
    remote = _write_remote(tmp_path / "global-agents")
    runtime = build_http_runtime(
        _config(tmp_path, turn_ttl_seconds=0.05, callback_rate_limit=20),
        engine=engine,
        dispatcher=dispatcher,
    )
    app = build_http_app(runtime)
    async with serve_app(app) as base:
        async with Client(f"{base}/mcp", auth=BearerAuth(TOKEN), raise_exceptions=True) as mcp:
            created = await mcp.call_tool(
                "create_room",
                {"topic": "Expiry", "rule": "rounds", "seats": [remote]},
            )
            room_id = created.structured_content["room_id"]
            await mcp.call_tool("advance_room", {"room_id": room_id, "wait_seconds": 0})
            payload = dispatcher.payloads[0]
            await asyncio.sleep(0.12)
            async with httpx2.AsyncClient() as client:
                expired = await client.post(
                    payload["callback_url"].replace(PUBLIC_URL, base),
                    json={"reply_token": payload["reply_token"], "content": "late"},
                )
                assert expired.status_code == 409

            created2 = await mcp.call_tool(
                "create_room",
                {"topic": "Closed", "rule": "rounds", "seats": [remote]},
            )
            room2 = created2.structured_content["room_id"]
            await mcp.call_tool("advance_room", {"room_id": room2, "wait_seconds": 0})
            payload2 = dispatcher.payloads[-1]
            await mcp.call_tool("close_room", {"room_id": room2})
            async with httpx2.AsyncClient() as client:
                closed = await client.post(
                    payload2["callback_url"].replace(PUBLIC_URL, base),
                    json={"reply_token": payload2["reply_token"], "content": "late"},
                )
                assert closed.status_code == 409


@pytest.mark.asyncio
async def test_wait_timeout_keepalives_and_overlapping_advance(tmp_path: Path) -> None:
    dispatcher = RecordingDispatcher()
    engine = _http_engine(tmp_path, dispatcher)
    remote = _write_remote(tmp_path / "global-agents")
    runtime = build_http_runtime(
        _config(tmp_path, wait_seconds=1, keepalive_seconds=0.05),
        engine=engine,
        dispatcher=dispatcher,
    )
    app = build_http_app(runtime)
    progress: list[tuple[float, str | None]] = []

    async def on_progress(value: float, _total: float | None, message: str | None) -> None:
        progress.append((value, message))

    async with serve_app(app) as base:
        async with Client(f"{base}/mcp", auth=BearerAuth(TOKEN), raise_exceptions=True) as mcp:
            created = await mcp.call_tool(
                "create_room",
                {"topic": "Wait", "rule": "rounds", "seats": [remote]},
            )
            room_id = created.structured_content["room_id"]
            first = asyncio.create_task(
                mcp.call_tool(
                    "advance_room",
                    {"room_id": room_id, "wait_seconds": 1},
                    progress_callback=on_progress,
                )
            )
            await asyncio.sleep(0.1)
            overlapping = await mcp.call_tool(
                "advance_room",
                {"room_id": room_id, "wait_seconds": 0},
            )
            assert overlapping.structured_content["status"] == "waiting_for_agent"
            assert overlapping.structured_content["pending_speakers"]
            timed_out = await first
            assert timed_out.structured_content["status"] == "waiting_for_agent"
            assert timed_out.structured_content["pending_speakers"]
            assert len(dispatcher.payloads) == 1
            assert progress
            assert any(message == "waiting_for_agent" for _value, message in progress)


@pytest.mark.asyncio
async def test_callback_auto_advance_and_cli_failure_persistence(tmp_path: Path) -> None:
    dispatcher = RecordingDispatcher()

    class FailingAdapter(ScriptedAdapter):
        async def execute(self, request):  # type: ignore[no-untyped-def]
            raise RuntimeError("cli seat exploded")

    engine = _http_engine(
        tmp_path,
        dispatcher,
        adapters={"codex": FailingAdapter("codex"), "cursor": ScriptedAdapter("cursor")},
    )
    remote = _write_remote(tmp_path / "global-agents")
    write_agent(
        tmp_path / "global-agents",
        {"name": "skeptic", "backend": "codex", "instructions": "skeptic"},
    )
    runtime = build_http_runtime(
        _config(tmp_path, callback_rate_limit=20),
        engine=engine,
        dispatcher=dispatcher,
    )
    app = build_http_app(runtime)
    async with serve_app(app) as base:
        async with Client(f"{base}/mcp", auth=BearerAuth(TOKEN), raise_exceptions=True) as mcp:
            created = await mcp.call_tool(
                "create_room",
                {
                    "topic": "Handoff",
                    "rule": "turn-based",
                    "seats": [remote, "skeptic"],
                },
            )
            room_id = created.structured_content["room_id"]
            await mcp.call_tool("advance_room", {"room_id": room_id, "wait_seconds": 0})
            payload = dispatcher.payloads[0]
            async with httpx2.AsyncClient() as client:
                accepted = await client.post(
                    payload["callback_url"].replace(PUBLIC_URL, base),
                    json={"reply_token": payload["reply_token"], "content": "remote done"},
                )
                assert accepted.status_code in {200, 202}
            failed = None
            for _ in range(50):
                failed = await mcp.call_tool("read_room", {"room_id": room_id})
                room = failed.structured_content["room"]
                if room.get("last_error"):
                    break
                await asyncio.sleep(0.05)
            assert failed is not None
            room = failed.structured_content["room"]
            assert room["status"] == "waiting_for_human"
            assert room["last_error"]
            assert "cli seat exploded" in room["last_error"]
            system = [
                message
                for message in failed.structured_content["messages"]
                if message["role"] == "system"
            ]
            assert system
            assert "cli seat exploded" in system[-1]["content"]


@pytest.mark.asyncio
async def test_cli_seats_use_isolated_empty_scratch_directories(tmp_path: Path) -> None:
    runner = FakeRunner([_ok(_codex_stdout("sess-1", "Hello from scratch"))])
    dispatcher = RecordingDispatcher()
    engine = _http_engine(
        tmp_path,
        dispatcher,
        adapters={"codex": CodexAdapter(runner=runner, binary="codex")},
    )
    write_agent(
        tmp_path / "global-agents",
        {"name": "skeptic", "backend": "codex", "instructions": "brief"},
    )
    runtime = build_http_runtime(_config(tmp_path), engine=engine, dispatcher=dispatcher)
    app = build_http_app(runtime)
    async with serve_app(app) as base:
        async with Client(f"{base}/mcp", auth=BearerAuth(TOKEN), raise_exceptions=True) as mcp:
            created = await mcp.call_tool(
                "create_room",
                {"topic": "Scratch", "rule": "rounds", "seats": ["skeptic"], "max_rounds": 1},
            )
            room_id = created.structured_content["room_id"]
            advanced = await mcp.call_tool("advance_room", {"room_id": room_id, "wait_seconds": 0})
            assert advanced.structured_content["messages"][0]["content"] == "Hello from scratch"
    assert runner.calls
    assert runner.calls[0]["empty"] is True
    cwd = str(runner.calls[0]["cwd"])
    assert "symposia-codex-" in cwd
    assert Path(cwd).exists() is False


def test_stdio_engine_helper_still_builds(tmp_path: Path) -> None:
    engine, _adapters = make_engine(tmp_path)
    assert engine.allow_grokbot is False


def test_http_wait_and_keepalive_defaults() -> None:
    from symposia.http import DEFAULT_KEEPALIVE_SECONDS, DEFAULT_WAIT_SECONDS

    assert DEFAULT_WAIT_SECONDS == 60
    assert 15 <= DEFAULT_KEEPALIVE_SECONDS <= 20


def test_list_agents_omits_grokbot_webhook_fields(tmp_path: Path) -> None:
    write_agent(
        tmp_path / "global-agents",
        {
            "name": "remote",
            "backend": "grokbot",
            "webhook_url": "https://example.invalid/hook",
            "headers": {"Authorization": "Bearer hidden"},
            "secret": "hidden-secret",
            "instructions": "remote",
        },
    )
    loaded = AgentRegistry(
        global_dir=tmp_path / "global-agents",
        repo_dir=tmp_path / "repo-agents",
        discover=False,
    ).load()
    listed = loaded["remote"].to_dict()
    assert "webhook_url" not in listed
    assert "headers" not in listed
    assert "secret" not in listed
    assert loaded["remote"].webhook_url == "https://example.invalid/hook"
