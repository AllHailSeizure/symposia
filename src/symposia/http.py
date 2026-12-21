"""Streamable HTTP MCP server, Grok Bot callbacks, and Funnel hardening."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import uvicorn
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount

from symposia.adapters import BackendAdapter, default_adapters
from symposia.agents import AgentRegistry
from symposia.engine import SymposiaEngine
from symposia.grokbot import CALLBACK_PATH_PREFIX, GrokBotDispatcher, HttpGrokBotDispatcher
from symposia.security import (
    DEFAULT_AUTH_RATE_LIMIT,
    DEFAULT_CALLBACK_RATE_LIMIT,
    MAX_REQUEST_BODY_BYTES,
    BearerAuthMiddleware,
    BodySizeLimitMiddleware,
    RateLimiter,
    callback_rate_limited,
    extract_bearer,
)
from symposia.server import build_server
from symposia.storage import TURN_TTL_SECONDS, PendingTurnError, Storage

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_WAIT_SECONDS = 60
DEFAULT_KEEPALIVE_SECONDS = 18.0
BEARER_TOKEN_ENV = "SYMPOSIA_BEARER_TOKEN"
PUBLIC_URL_ENV = "SYMPOSIA_PUBLIC_URL"
REPO_ALLOWLIST_ENV = "SYMPOSIA_REPO_AGENT_ALLOWLIST"


@dataclass
class ServeConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    public_url: str = ""
    bearer_token: str = ""
    db_path: str | Path | None = None
    repo_agent_allowlist: tuple[Path, ...] = ()
    wait_seconds: int = DEFAULT_WAIT_SECONDS
    keepalive_seconds: float = DEFAULT_KEEPALIVE_SECONDS
    turn_ttl_seconds: float = TURN_TTL_SECONDS
    auth_rate_limit: int = DEFAULT_AUTH_RATE_LIMIT
    callback_rate_limit: int = DEFAULT_CALLBACK_RATE_LIMIT
    max_body_bytes: int = MAX_REQUEST_BODY_BYTES
    global_agents_dir: Path | None = None
    repo_agents_dir: Path | None = None


@dataclass
class TaskTracker:
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def drain(self) -> None:
        pending = list(self.tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.tasks.clear()


@dataclass
class HttpRuntime:
    engine: SymposiaEngine
    config: ServeConfig
    tracker: TaskTracker
    callback_limiter: RateLimiter
    mcp: MCPServer


def load_serve_config(
    *,
    host: str | None = None,
    port: int | None = None,
    allow_repo_agents: list[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> ServeConfig:
    env = os.environ if environ is None else environ
    public_url = str(env.get(PUBLIC_URL_ENV, "")).strip()
    token = str(env.get(BEARER_TOKEN_ENV, "")).strip()
    if not public_url:
        raise ValueError(f"{PUBLIC_URL_ENV} is required for symposia serve")
    if not token:
        raise ValueError(f"{BEARER_TOKEN_ENV} is required for symposia serve")
    allowlist = [Path(item) for item in (allow_repo_agents or [])]
    raw_allow = str(env.get(REPO_ALLOWLIST_ENV, "")).strip()
    if raw_allow:
        allowlist.extend(Path(item) for item in raw_allow.split(os.pathsep) if item.strip())
    return ServeConfig(
        host=host or DEFAULT_HOST,
        port=DEFAULT_PORT if port is None else port,
        public_url=public_url,
        bearer_token=token,
        repo_agent_allowlist=tuple(allowlist),
    )


def build_http_runtime(
    config: ServeConfig,
    *,
    engine: SymposiaEngine | None = None,
    adapters: Mapping[str, BackendAdapter] | None = None,
    dispatcher: GrokBotDispatcher | None = None,
) -> HttpRuntime:
    if engine is None:
        registry = AgentRegistry(
            global_dir=config.global_agents_dir,
            repo_dir=config.repo_agents_dir,
            allow_repo_agents=False,
            repo_agent_allowlist=config.repo_agent_allowlist,
        )
        engine = SymposiaEngine(
            storage=Storage(config.db_path),
            registry=registry,
            adapters=dict(adapters) if adapters is not None else default_adapters(),
            allow_grokbot=True,
            grokbot_dispatcher=dispatcher or HttpGrokBotDispatcher(),
            public_url=config.public_url,
            turn_ttl_seconds=config.turn_ttl_seconds,
            persist_cli_failures=True,
        )
    else:
        engine.allow_grokbot = True
        engine.persist_cli_failures = True
        if engine.grokbot_dispatcher is None:
            engine.grokbot_dispatcher = dispatcher or HttpGrokBotDispatcher()
        if not engine.public_url:
            engine.public_url = config.public_url
        engine.turn_ttl_seconds = config.turn_ttl_seconds
    tracker = TaskTracker()
    runtime = HttpRuntime(
        engine=engine,
        config=config,
        tracker=tracker,
        callback_limiter=RateLimiter(config.callback_rate_limit),
        mcp=build_server(engine=engine),
    )
    _register_http_advance(runtime)
    _register_callback_routes(runtime)
    _register_health_route(runtime)
    return runtime


def build_http_app(runtime: HttpRuntime) -> Any:
    mcp_app = runtime.mcp.streamable_http_app(
        max_request_body_size=runtime.config.max_body_bytes,
        transport_security=_transport_security(runtime.config),
        host=runtime.config.host,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with runtime.mcp.session_manager.run():
            try:
                yield
            finally:
                await runtime.tracker.drain()

    inner = Starlette(
        routes=[Mount("/", app=mcp_app)],
        lifespan=lifespan,
    )
    return BodySizeLimitMiddleware(
        BearerAuthMiddleware(
            inner,
            runtime.config.bearer_token,
            RateLimiter(runtime.config.auth_rate_limit),
        ),
        max_bytes=runtime.config.max_body_bytes,
    )


def serve_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="symposia serve")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--allow-repo-agents",
        action="append",
        default=[],
        metavar="DIR",
        help="Allow repository agent definitions from this directory.",
    )
    args = parser.parse_args(argv)
    config = load_serve_config(
        host=args.host,
        port=args.port,
        allow_repo_agents=args.allow_repo_agents,
    )
    runtime = build_http_runtime(config)
    app = build_http_app(runtime)
    uvicorn.run(app, host=config.host, port=config.port, log_level="info")


def _register_http_advance(runtime: HttpRuntime) -> None:
    runtime.mcp.remove_tool("advance_room")

    @runtime.mcp.tool()
    async def advance_room(
        room_id: str,
        rounds: int | None = None,
        wait_seconds: int | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Run the next automated step and wait for Grok Bot seats when needed."""

        wait = runtime.config.wait_seconds if wait_seconds is None else wait_seconds
        if isinstance(wait, bool) or not isinstance(wait, int) or wait < 0:
            raise ValueError("wait_seconds must be a non-negative integer")
        started = await runtime.engine.read_room(room_id)
        since_id = started["messages"][-1]["id"] if started["messages"] else 0
        result = await runtime.engine.advance_room(room_id=room_id, rounds=rounds)
        if wait == 0 or result["status"] != "waiting_for_agent":
            return result
        return await wait_for_async_turns(
            runtime,
            room_id=room_id,
            wait_seconds=wait,
            since_message_id=since_id,
            ctx=ctx,
            initial=result,
        )


def _register_health_route(runtime: HttpRuntime) -> None:
    @runtime.mcp.custom_route("/health", methods=["GET"])
    async def health_route(_request: Request) -> Response:
        return JSONResponse({"status": "ok"})


def _register_callback_routes(runtime: HttpRuntime) -> None:
    @runtime.mcp.custom_route(
        CALLBACK_PATH_PREFIX + "/{room_id}/{seat_id}/{turn_id}",
        methods=["POST"],
    )
    async def grokbot_callback(request: Request) -> Response:
        limited = callback_rate_limited(runtime.callback_limiter, request)
        if limited is not None:
            return limited
        room_id = request.path_params["room_id"]
        seat_id = request.path_params["seat_id"]
        turn_id = request.path_params["turn_id"]
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        token = payload.get("reply_token") or payload.get("token")
        if not token:
            token = extract_bearer(request.headers.get("authorization"))
        if not isinstance(token, str) or not token.strip():
            return JSONResponse({"error": "missing reply token"}, status_code=401)
        content = payload.get("content") or payload.get("text") or payload.get("reply")
        if not isinstance(content, str) or not content.strip():
            return JSONResponse({"error": "content is required"}, status_code=400)
        try:
            accepted = await runtime.engine.accept_callback_reply(
                room_id=room_id,
                seat_id=seat_id,
                turn_id=turn_id,
                token=token.strip(),
                content=content,
            )
        except PendingTurnError as exc:
            return _callback_error(runtime.engine, room_id, turn_id, token.strip(), exc)
        except ValueError as exc:
            message = str(exc)
            if "closed" in message.lower():
                return JSONResponse({"error": message}, status_code=409)
            return JSONResponse({"error": message}, status_code=400)
        runtime.tracker.spawn(runtime.engine.auto_advance_after_callback(room_id))
        return JSONResponse(accepted, status_code=202)


async def wait_for_async_turns(
    runtime: HttpRuntime,
    *,
    room_id: str,
    wait_seconds: int,
    since_message_id: int,
    ctx: Context | None,
    initial: dict[str, Any],
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    next_keepalive = loop.time() + runtime.config.keepalive_seconds
    progress = 0
    latest = initial
    while True:
        view = await runtime.engine.read_room(room_id)
        pending = runtime.engine.storage.list_pending_turns(room_id)
        status = view["room"]["status"]
        messages = [
            message
            for message in view["messages"]
            if message["id"] > since_message_id
        ]
        latest = {
            "room_id": room_id,
            "messages": messages,
            "status": status,
            "next_speaker": view["next_speaker"],
            "pending_speakers": view["pending_speakers"],
            "rounds_completed": view["room"]["rounds_completed"],
        }
        if status != "waiting_for_agent" and not pending:
            return latest
        now = loop.time()
        if now >= deadline:
            latest["status"] = "waiting_for_agent"
            return latest
        if ctx is not None and now >= next_keepalive:
            progress += 1
            with contextlib.suppress(Exception):
                await ctx.report_progress(
                    progress,
                    None,
                    "waiting_for_agent",
                )
            next_keepalive = now + runtime.config.keepalive_seconds
        await asyncio.sleep(min(0.05, max(deadline - now, 0.01)))


def _callback_error(
    engine: SymposiaEngine,
    room_id: str,
    turn_id: str,
    token: str,
    exc: PendingTurnError,
) -> JSONResponse:
    detail = str(exc)
    lowered = detail.lower()
    if "token" in lowered:
        return JSONResponse({"error": "invalid reply token"}, status_code=403)
    try:
        room = engine.storage.get_room(room_id)
        if room.status == "closed":
            return JSONResponse({"error": "room is closed"}, status_code=409)
    except KeyError:
        return JSONResponse({"error": "room not found"}, status_code=409)
    turn = engine.storage.get_pending_turn(turn_id)
    if turn is None:
        return JSONResponse({"error": detail}, status_code=409)
    if turn.status != "pending":
        return JSONResponse({"error": f"turn is {turn.status}"}, status_code=409)
    if "closed" in lowered or "already" in lowered or "expired" in lowered:
        return JSONResponse({"error": detail}, status_code=409)
    return JSONResponse({"error": detail}, status_code=409)


def _transport_security(config: ServeConfig) -> TransportSecuritySettings:
    hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
    origins = ["http://127.0.0.1", "http://localhost", "http://[::1]"]
    parsed = urlparse(config.public_url)
    if parsed.hostname:
        hosts.extend([parsed.hostname, f"{parsed.hostname}:*"])
        if parsed.scheme and parsed.netloc:
            origins.append(f"{parsed.scheme}://{parsed.netloc}")
    if config.host not in {"127.0.0.1", "localhost", "::1"}:
        hosts.extend([config.host, f"{config.host}:*"])
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)
