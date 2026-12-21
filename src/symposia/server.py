"""Stdio MCP tools over :class:`symposia.engine.SymposiaEngine`."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Mapping

from mcp.server.mcpserver import MCPServer

from symposia import __version__
from symposia.adapters import BackendAdapter, default_adapters
from symposia.agents import AgentRegistry
from symposia.engine import SymposiaEngine
from symposia.storage import Storage

RuleName = Literal["turn-based", "rounds", "open-brainstorm", "second-opinion"]
RoundsModeName = Literal["sequential", "parallel"]
StatusName = Literal["active", "waiting_for_human", "waiting_for_agent", "closed"]


def build_server(
    *,
    engine: SymposiaEngine | None = None,
    db_path: str | Path | None = None,
    registry: AgentRegistry | None = None,
    adapters: Mapping[str, BackendAdapter] | None = None,
) -> MCPServer:
    """Build an MCP server. Pass ``engine`` in tests to isolate storage and CLIs."""

    if engine is None:
        engine = SymposiaEngine(
            storage=Storage(db_path),
            registry=registry or AgentRegistry(),
            adapters=dict(adapters) if adapters is not None else default_adapters(),
        )
    mcp = MCPServer(
        "symposia",
        instructions=(
            "Text-only multi-agent Symposia rooms. "
            "Create a room, post messages, and advance automated seats."
        ),
        version=__version__,
    )
    _register_tools(mcp, engine)
    return mcp


def _register_tools(mcp: MCPServer, engine: SymposiaEngine) -> None:
    @mcp.tool()
    async def create_room(
        topic: str,
        rule: RuleName,
        seats: list[Any],
        max_rounds: int | None = None,
        temporary: bool = False,
        rounds_mode: RoundsModeName = "sequential",
    ) -> dict[str, Any]:
        """Create a Symposia room.

        Each seat is "human", "host", a reusable agent name, or an object with
        name, kind, an optional agent preset, and per-call overrides. Returns
        the room id, status, roster, and next speaker.
        """

        return await engine.create_room(
            topic=topic,
            rule=rule,
            seats=seats,
            max_rounds=max_rounds,
            temporary=temporary,
            rounds_mode=rounds_mode,
        )

    @mcp.tool()
    async def second_opinion(
        prompt: str,
        seats: list[Any],
        context: str | None = None,
    ) -> dict[str, Any]:
        """Open a temporary room, record the prompt and optional context, and run one parallel pass.

        The room stays open for follow-up ``post_message`` and ``advance_room``
        calls. ``close_room`` deletes a temporary room.
        """

        return await engine.second_opinion(prompt=prompt, seats=seats, context=context)

    @mcp.tool()
    async def post_message(
        room_id: str,
        sender: str,
        content: str,
        advance: bool = False,
    ) -> dict[str, Any]:
        """Append a message. When ``advance`` is true, run the next automated step afterward."""

        return await engine.post_message(
            room_id=room_id,
            sender=sender,
            content=content,
            advance=advance,
        )

    @mcp.tool()
    async def advance_room(room_id: str, rounds: int | None = None) -> dict[str, Any]:
        """Run the next automated step.

        Turn-based rooms speak in roster order until a person is next, or for
        one full lap when every seat is automated. ``rounds`` rooms run that
        many passes (default 1), sequentially or in parallel. Open-brainstorm
        and second-opinion rooms run one parallel burst. ``max_rounds`` caps
        rounds and open-brainstorm rooms.
        """

        return await engine.advance_room(room_id=room_id, rounds=rounds)

    @mcp.tool()
    async def read_room(room_id: str, since_message_id: int | None = None) -> dict[str, Any]:
        """Return room metadata, the roster, and messages newer than ``since_message_id``."""

        return await engine.read_room(room_id=room_id, since_message_id=since_message_id)

    @mcp.tool()
    async def list_rooms(
        status: StatusName | None = None,
        include_temporary: bool = False,
    ) -> dict[str, Any]:
        """List room summaries and last activity. Temporary rooms are hidden unless requested."""

        return await engine.list_rooms(status=status, include_temporary=include_temporary)

    @mcp.tool()
    async def list_agents() -> dict[str, Any]:
        """List reusable agent definitions and the server defaults."""

        return await engine.list_agents()

    @mcp.tool()
    async def close_room(room_id: str) -> dict[str, Any]:
        """Close a room. Temporary rooms are deleted with their seats and messages."""

        return await engine.close_room(room_id=room_id)
