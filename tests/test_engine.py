"""Room rules and turn taking."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from symposium.adapters.base import BackendError
from symposium.adapters.codex import CodexAdapter
from symposium.adapters.runner import CommandResult
from symposium.agents import AgentRegistry
from symposium.engine import SymposiumEngine
from symposium.models import DEFAULT_TIMEOUT_SECONDS
from symposium.storage import Storage
from tests.support import FakeRunner, make_engine, write_agent


def _agent(name: str, backend: str = "codex", **extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": name,
        "kind": "agent",
        "backend": backend,
        "instructions": f"{name} instructions",
    }
    payload.update(extra)
    return payload


@pytest.mark.asyncio
async def test_turn_based_runs_until_a_person_and_post_advance(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    created = await engine.create_room(
        topic="Launch review",
        rule="turn-based",
        seats=["human", _agent("skeptic"), _agent("advocate")],
    )
    assert created["status"] == "waiting_for_human"
    assert created["next_speaker"]["name"] == "human"
    assert created["pending_speakers"] == []

    stalled = await engine.advance_room(created["room_id"])
    assert stalled["messages"] == []
    assert stalled["status"] == "waiting_for_human"

    posted = await engine.post_message(created["room_id"], "human", "MARKER-SEED")
    assert posted["message_id"] == 1
    assert posted["status"] == "active"
    assert posted["next_speaker"]["name"] == "skeptic"
    assert posted["messages"] == []

    advanced = await engine.advance_room(created["room_id"])
    assert [message["sender"] for message in advanced["messages"]] == ["skeptic", "advocate"]
    assert advanced["status"] == "waiting_for_human"
    assert advanced["next_speaker"]["name"] == "human"
    codex = adapters["codex"]
    assert "MARKER-SEED" in codex.calls[0].prompt
    assert "Standing instructions" in codex.calls[0].prompt
    assert "skeptic instructions" in codex.calls[0].prompt
    assert "Topic: Launch review" in codex.calls[0].prompt
    assert "skeptic reply 1" in codex.calls[1].prompt
    assert codex.calls[0].session_id is None

    follow = await engine.post_message(created["room_id"], "human", "MARKER-NEXT", advance=True)
    assert follow["message_id"] == 4
    assert [message["sender"] for message in follow["messages"]] == ["skeptic", "advocate"]
    assert follow["status"] == "waiting_for_human"
    skeptic_again = codex.calls[2]
    assert skeptic_again.session_id == "codex-session-1"
    assert "MARKER-NEXT" in skeptic_again.prompt
    assert "advocate reply 2" in skeptic_again.prompt
    assert "MARKER-SEED" not in skeptic_again.prompt
    assert "Standing instructions" not in skeptic_again.prompt
    assert "skeptic reply 1" not in skeptic_again.prompt

    roster = (await engine.read_room(created["room_id"]))["roster"]
    skeptic = next(seat for seat in roster if seat["name"] == "skeptic")
    assert skeptic["session_id"] == "codex-session-1"
    assert skeptic["last_seen_message_id"] > 0


@pytest.mark.asyncio
async def test_turn_based_all_agents_take_one_lap(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    created = await engine.create_room(
        topic="Lap",
        rule="turn-based",
        seats=[_agent("skeptic"), _agent("advocate")],
    )
    assert created["status"] == "active"
    assert [seat["name"] for seat in created["pending_speakers"]] == ["skeptic", "advocate"]
    first = await engine.advance_room(created["room_id"])
    second = await engine.advance_room(created["room_id"])
    assert [message["sender"] for message in first["messages"]] == ["skeptic", "advocate"]
    assert first["status"] == "active"
    assert first["next_speaker"]["name"] == "skeptic"
    assert [message["sender"] for message in second["messages"]] == ["skeptic", "advocate"]
    assert len(adapters["codex"].calls) == 4
    assert adapters["codex"].calls[2].session_id == "codex-session-1"
    assert "advocate reply 2" in adapters["codex"].calls[2].prompt


@pytest.mark.asyncio
async def test_host_without_backend_waits_and_host_with_backend_speaks(tmp_path: Path) -> None:
    engine, _adapters = make_engine(tmp_path)
    waiting = await engine.create_room(
        topic="Facilitation",
        rule="turn-based",
        seats=["host", _agent("skeptic")],
    )
    assert waiting["status"] == "waiting_for_human"
    assert waiting["next_speaker"]["name"] == "host"
    moved = await engine.post_message(waiting["room_id"], "host", "Your turn", advance=True)
    assert [message["sender"] for message in moved["messages"]] == ["skeptic"]
    assert moved["status"] == "waiting_for_human"

    hosted = await engine.create_room(
        topic="Facilitation",
        rule="open-brainstorm",
        seats=[
            "host",
            {"name": "moderator", "kind": "host", "backend": "codex", "instructions": "keep time"},
            _agent("skeptic"),
        ],
    )
    burst = await engine.advance_room(hosted["room_id"])
    assert [message["sender"] for message in burst["messages"]] == ["moderator", "skeptic"]
    assert burst["status"] == "waiting_for_human"
    assert burst["next_speaker"]["name"] == "host"


@pytest.mark.asyncio
async def test_rounds_sequential_parallel_and_max_rounds(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    sequential = await engine.create_room(
        topic="Rounds",
        rule="rounds",
        seats=[_agent("skeptic"), _agent("advocate")],
        max_rounds=2,
        rounds_mode="sequential",
    )
    await engine.post_message(sequential["room_id"], "human", "SEED")
    capped = await engine.advance_room(sequential["room_id"], rounds=5)
    assert capped["rounds_completed"] == 2
    assert capped["status"] == "closed"
    assert [message["sender"] for message in capped["messages"]] == [
        "skeptic",
        "advocate",
        "skeptic",
        "advocate",
    ]
    assert all(message["round_number"] in {1, 2} for message in capped["messages"])
    calls = adapters["codex"].calls
    assert "SEED" in calls[0].prompt
    assert "skeptic reply 1" in calls[1].prompt
    assert calls[2].session_id == "codex-session-1"
    assert "Standing instructions" not in calls[2].prompt
    assert "advocate reply 2" in calls[2].prompt
    assert "SEED" not in calls[2].prompt
    assert "skeptic reply 1" not in calls[2].prompt
    with pytest.raises(ValueError, match="closed"):
        await engine.advance_room(sequential["room_id"])

    parallel_engine, parallel_adapters = make_engine(tmp_path / "parallel")
    parallel = await parallel_engine.create_room(
        topic="Parallel rounds",
        rule="rounds",
        seats=[_agent("skeptic"), _agent("advocate")],
        rounds_mode="parallel",
    )
    await parallel_engine.post_message(parallel["room_id"], "ada", "SEED")
    first = await parallel_engine.advance_room(parallel["room_id"])
    assert first["status"] == "waiting_for_human"
    assert first["rounds_completed"] == 1
    parallel_calls = parallel_adapters["codex"].calls
    assert "SEED" in parallel_calls[0].prompt and "SEED" in parallel_calls[1].prompt
    assert "reply" not in parallel_calls[0].prompt
    assert "reply" not in parallel_calls[1].prompt
    assert parallel_calls[0].session_id is None and parallel_calls[1].session_id is None

    second = await parallel_engine.advance_room(parallel["room_id"], rounds=1)
    assert second["status"] == "waiting_for_human"
    assert second["rounds_completed"] == 2
    assert parallel_calls[2].session_id == "codex-session-1"
    assert parallel_calls[3].session_id == "codex-session-2"
    assert "advocate reply 2" in parallel_calls[2].prompt
    assert "skeptic reply 1" not in parallel_calls[2].prompt
    assert "skeptic reply 1" in parallel_calls[3].prompt
    assert "advocate reply 2" not in parallel_calls[3].prompt
    assert "Standing instructions" not in parallel_calls[2].prompt


@pytest.mark.asyncio
async def test_open_brainstorm_burst_and_cap(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    room = await engine.create_room(
        topic="Ideas",
        rule="open-brainstorm",
        seats=["human", _agent("skeptic"), _agent("advocate", backend="cursor")],
        max_rounds=1,
    )
    await engine.post_message(room["room_id"], "human", "What if we shipped it?")
    burst = await engine.advance_room(room["room_id"])
    assert [message["sender"] for message in burst["messages"]] == ["skeptic", "advocate"]
    assert burst["status"] == "closed"
    assert "What if we shipped it?" in adapters["codex"].calls[0].prompt
    assert "What if we shipped it?" in adapters["cursor"].calls[0].prompt
    assert adapters["cursor"].calls[0].prompt != ""
    assert "reply" not in adapters["codex"].calls[0].prompt
    assert "reply" not in adapters["cursor"].calls[0].prompt
    with pytest.raises(ValueError, match="closed"):
        await engine.post_message(room["room_id"], "human", "too late")


@pytest.mark.asyncio
async def test_second_opinion_stays_open_until_close_prunes(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    result = await engine.second_opinion(
        prompt="Is this plan sound?",
        context="The plan skips rollback.",
        seats=[_agent("skeptic"), _agent("advocate")],
    )
    assert result["status"] == "waiting_for_human"
    assert [item["name"] for item in result["responses"]] == ["skeptic", "advocate"]
    assert "Is this plan sound?" in adapters["codex"].calls[0].prompt
    assert "The plan skips rollback." in adapters["codex"].calls[0].prompt
    assert "reply" not in adapters["codex"].calls[0].prompt

    listed = await engine.list_rooms()
    assert listed["rooms"] == []
    visible = await engine.list_rooms(include_temporary=True)
    assert [room["id"] for room in visible["rooms"]] == [result["room_id"]]
    assert visible["rooms"][0]["temporary"] is True
    assert visible["rooms"][0]["message_count"] == 4

    follow = await engine.post_message(result["room_id"], "human", "Consider the outage", advance=True)
    assert len(follow["messages"]) == 2
    assert "Consider the outage" in adapters["codex"].calls[2].prompt
    assert adapters["codex"].calls[2].session_id == "codex-session-1"
    assert "Standing instructions" not in adapters["codex"].calls[2].prompt

    snapshot = await engine.read_room(result["room_id"], since_message_id=4)
    assert snapshot["messages"][0]["id"] == 5
    assert snapshot["room"]["temporary"] is True

    closed = await engine.close_room(result["room_id"])
    assert closed["pruned"] is True
    assert closed["status"] == "closed"
    assert closed["message_count"] == 7
    with pytest.raises(ValueError, match="not found"):
        await engine.read_room(result["room_id"])
    assert (await engine.list_rooms(include_temporary=True))["rooms"] == []


@pytest.mark.asyncio
async def test_second_opinion_failure_prunes_the_room(tmp_path: Path) -> None:
    class Boom:
        name = "codex"

        async def execute(self, request: object) -> object:
            raise BackendError("cli failed")

    engine = SymposiumEngine(
        storage=Storage(tmp_path / "symposium.db"),
        registry=AgentRegistry(global_dir=tmp_path / "g", repo_dir=tmp_path / "r", discover=False),
        adapters={"codex": Boom()},
    )
    with pytest.raises(BackendError, match="cli failed"):
        await engine.second_opinion(prompt="check this", seats=[_agent("skeptic")])
    assert (await engine.list_rooms(include_temporary=True))["rooms"] == []


@pytest.mark.asyncio
async def test_seat_precedence_reaches_the_backend(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    write_agent(
        tmp_path / "global-agents",
        {
            "name": "skeptic",
            "backend": "codex",
            "model": "file-model",
            "effort": "low",
            "network": True,
            "instructions": "file instructions",
            "timeout_seconds": 20,
        },
    )
    created = await engine.create_room(
        topic="Precedence",
        rule="turn-based",
        seats=[{"agent": "skeptic", "network": False, "model": "call-model"}],
    )
    assert created["status"] == "active"
    roster = created["roster"][0]
    assert roster["network"] is False
    assert roster["model"] == "call-model"
    assert roster["effort"] == "low"
    assert roster["timeout_seconds"] == 20
    assert roster["instructions"] == "file instructions"
    await engine.advance_room(created["room_id"])
    call = adapters["codex"].calls[0]
    assert call.model == "call-model"
    assert call.effort == "low"
    assert call.network is False
    assert call.timeout_seconds == 20
    assert "file instructions" in call.fresh_prompt

    listed = await engine.list_agents()
    assert listed["defaults"]["network"] is False
    assert listed["defaults"]["timeout_seconds"] == DEFAULT_TIMEOUT_SECONDS
    assert listed["agents"][0]["source"] == "global"
    assert listed["agents"][0]["network"] is True


@pytest.mark.asyncio
async def test_close_permanent_room_keeps_history(tmp_path: Path) -> None:
    engine, _adapters = make_engine(tmp_path)
    created = await engine.create_room(topic="Keep", rule="turn-based", seats=[_agent("skeptic")])
    await engine.advance_room(created["room_id"])
    closed = await engine.close_room(created["room_id"])
    assert closed["pruned"] is False
    assert closed["message_count"] == 1
    assert closed["status"] == "closed"
    saved = await engine.read_room(created["room_id"])
    assert saved["room"]["status"] == "closed"
    assert len(saved["messages"]) == 1
    hidden = await engine.list_rooms(status="active")
    assert hidden["rooms"] == []
    waiting = await engine.list_rooms(status="closed")
    assert [room["id"] for room in waiting["rooms"]] == [created["room_id"]]


@pytest.mark.asyncio
async def test_resume_failure_persists_the_new_session(tmp_path: Path) -> None:
    def codex_event(thread_id: str, text: str) -> str:
        return "\n".join(
            json.dumps(event)
            for event in (
                {"type": "thread.started", "thread_id": thread_id},
                {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            )
        )

    runner = FakeRunner(
        [
            CommandResult(returncode=0, stdout=codex_event("sess-1", "first answer"), stderr=""),
            CommandResult(returncode=1, stdout="", stderr="missing session"),
            CommandResult(returncode=0, stdout=codex_event("sess-2", "recovered answer"), stderr=""),
        ]
    )
    engine = SymposiumEngine(
        storage=Storage(tmp_path / "symposium.db"),
        registry=AgentRegistry(global_dir=tmp_path / "g", repo_dir=tmp_path / "r", discover=False),
        adapters={"codex": CodexAdapter(runner=runner, binary="codex")},
    )
    created = await engine.create_room(topic="Resume", rule="turn-based", seats=[_agent("skeptic")])
    await engine.post_message(created["room_id"], "ada", "MARKER-OLD")
    first = await engine.advance_room(created["room_id"])
    assert first["messages"][0]["content"] == "first answer"
    await engine.post_message(created["room_id"], "ada", "MARKER-NEW")
    second = await engine.advance_room(created["room_id"])
    assert second["messages"][0]["content"] == "recovered answer"
    resume_call, fallback_call = runner.calls[1], runner.calls[2]
    assert "resume" in resume_call["args"]  # type: ignore[operator]
    assert "MARKER-NEW" in str(resume_call["stdin"])
    assert "MARKER-OLD" not in str(resume_call["stdin"])
    assert "Standing instructions" not in str(resume_call["stdin"])
    assert "MARKER-OLD" in str(fallback_call["stdin"])
    assert "MARKER-NEW" in str(fallback_call["stdin"])
    assert "skeptic instructions" in str(fallback_call["stdin"])
    assert "Topic: Resume" in str(fallback_call["stdin"])
    roster = (await engine.read_room(created["room_id"]))["roster"]
    assert roster[0]["session_id"] == "sess-2"


def test_engine_module_is_transport_agnostic() -> None:
    source = Path(__file__).resolve().parents[1].joinpath("src/symposium/engine.py").read_text(encoding="utf-8")
    assert "mcp" not in source
    assert "SymposiumEngine" in source
