"""End-to-end MCP tool calls for the stdio server surface."""

from __future__ import annotations

import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

import pytest
from mcp import Client

from symposia.server import build_server
from tests.support import make_engine, write_agent


@pytest.mark.asyncio
async def test_all_eight_tools(tmp_path: Path) -> None:
    write_agent(
        tmp_path / "global-agents",
        {
            "name": "skeptic",
            "backend": "codex",
            "model": "gpt-5.3-codex",
            "effort": "high",
            "network": False,
            "instructions": "Challenge assumptions, surface edge cases, and keep responses under 200 words.",
        },
    )
    engine, adapters = make_engine(tmp_path)
    server = build_server(engine=engine)
    async with Client(server, raise_exceptions=True) as client:
        listed = await client.list_tools()
        assert {tool.name for tool in listed.tools} == {
            "create_room",
            "second_opinion",
            "post_message",
            "advance_room",
            "read_room",
            "list_rooms",
            "list_agents",
            "close_room",
        }

        agents = await client.call_tool("list_agents", {})
        assert agents.is_error is False
        assert agents.structured_content is not None
        listed_agents = {agent["name"]: agent for agent in agents.structured_content["agents"]}
        assert listed_agents["skeptic"]["source"] == "global"
        assert listed_agents["architect"]["source"] == "builtin"
        assert agents.structured_content["defaults"]["network"] is False

        created = await client.call_tool(
            "create_room",
            {
                "topic": "Ship the migration",
                "rule": "turn-based",
                "seats": ["human", "skeptic"],
                "rounds_mode": "sequential",
            },
        )
        assert created.structured_content is not None
        room_id = created.structured_content["room_id"]
        assert created.structured_content["status"] == "waiting_for_human"
        assert created.structured_content["next_speaker"]["name"] == "human"
        assert [seat["name"] for seat in created.structured_content["roster"]] == ["human", "skeptic"]

        empty = await client.call_tool("read_room", {"room_id": room_id})
        assert empty.structured_content is not None
        assert empty.structured_content["messages"] == []
        assert empty.structured_content["room"]["topic"] == "Ship the migration"

        posted = await client.call_tool(
            "post_message",
            {
                "room_id": room_id,
                "sender": "human",
                "content": "We should cut scope.",
                "advance": True,
            },
        )
        assert posted.structured_content is not None
        assert posted.structured_content["status"] == "waiting_for_human"
        assert posted.structured_content["messages"][0]["sender"] == "skeptic"
        assert "We should cut scope." in adapters["codex"].calls[0].prompt

        stalled = await client.call_tool("advance_room", {"room_id": room_id})
        assert stalled.structured_content is not None
        assert stalled.structured_content["messages"] == []
        assert stalled.structured_content["status"] == "waiting_for_human"

        since = posted.structured_content["message_id"]
        reread = await client.call_tool(
            "read_room",
            {"room_id": room_id, "since_message_id": since},
        )
        assert reread.structured_content is not None
        assert [message["sender"] for message in reread.structured_content["messages"]] == ["skeptic"]

        rooms = await client.call_tool("list_rooms", {"status": "waiting_for_human"})
        assert rooms.structured_content is not None
        assert [room["id"] for room in rooms.structured_content["rooms"]] == [room_id]
        assert rooms.structured_content["rooms"][0]["last_activity"]

        rounds = await client.call_tool(
            "create_room",
            {
                "topic": "One pass",
                "rule": "rounds",
                "seats": ["skeptic"],
                "max_rounds": 1,
                "rounds_mode": "parallel",
            },
        )
        assert rounds.structured_content is not None
        rounds_id = rounds.structured_content["room_id"]
        advanced = await client.call_tool("advance_room", {"room_id": rounds_id, "rounds": 4})
        assert advanced.structured_content is not None
        assert advanced.structured_content["status"] == "closed"
        assert advanced.structured_content["rounds_completed"] == 1
        assert len(advanced.structured_content["messages"]) == 1

        opinion = await client.call_tool(
            "second_opinion",
            {
                "prompt": "Is the rollback story complete?",
                "seats": ["skeptic"],
                "context": "The draft has no backout step.",
            },
        )
        assert opinion.structured_content is not None
        opinion_id = opinion.structured_content["room_id"]
        assert opinion.structured_content["responses"][0]["name"] == "skeptic"
        hidden = await client.call_tool("list_rooms", {"include_temporary": False})
        assert hidden.structured_content is not None
        assert opinion_id not in {room["id"] for room in hidden.structured_content["rooms"]}
        shown = await client.call_tool("list_rooms", {"include_temporary": True})
        assert shown.structured_content is not None
        assert opinion_id in {room["id"] for room in shown.structured_content["rooms"]}

        pruned = await client.call_tool("close_room", {"room_id": opinion_id})
        assert pruned.structured_content is not None
        assert pruned.structured_content["pruned"] is True
        assert pruned.structured_content["status"] == "closed"
        assert pruned.structured_content["message_count"] == 3

        kept = await client.call_tool("close_room", {"room_id": room_id})
        assert kept.structured_content is not None
        assert kept.structured_content["pruned"] is False
        assert kept.structured_content["status"] == "closed"
        assert kept.structured_content["message_count"] >= 2

        rejected = await client.call_tool("advance_room", {"room_id": room_id})
        assert rejected.is_error is True


def test_console_and_module_entry_points() -> None:
    scripts = {entry.name: entry.value for entry in entry_points(group="console_scripts")}
    assert scripts["symposia"] == "symposia.cli:main"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import symposia, symposia.cli, symposia.__main__; assert callable(symposia.cli.main)",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
