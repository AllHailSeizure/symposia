"""Room rules and turn taking."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from symposia.adapters.base import BackendError, ExecutionRequest, ExecutionResult
from symposia.adapters.codex import CodexAdapter
from symposia.adapters.runner import CommandResult
from symposia.agents import AgentRegistry
from symposia.engine import SymposiaEngine
from symposia.models import DEFAULT_TIMEOUT_SECONDS
from symposia.storage import PendingTurnError, Storage
from tests.support import FakeRunner, _speaker, make_engine, write_agent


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

    engine = SymposiaEngine(
        storage=Storage(tmp_path / "symposia.db"),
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
    skeptic = next(agent for agent in listed["agents"] if agent["name"] == "skeptic")
    assert skeptic["source"] == "global"
    assert skeptic["network"] is True
    builtins = [agent for agent in listed["agents"] if agent["source"] == "builtin"]
    assert {agent["name"] for agent in builtins} == {
        "architect",
        "problem-finder",
        "researcher",
        "simplifier",
        "synthesizer",
    }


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
    engine = SymposiaEngine(
        storage=Storage(tmp_path / "symposia.db"),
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


class _HoldAdapter:
    """Blocks inside the backend so tests can overlap two callers."""

    def __init__(self, release_after: int = 1) -> None:
        self.name = "codex"
        self.release_after = release_after
        self.calls: list[ExecutionRequest] = []
        self.inflight = 0
        self.max_inflight = 0
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        self.calls.append(request)
        if self.inflight >= self.release_after:
            self.reached.set()
        try:
            await self.release.wait()
        finally:
            self.inflight -= 1
        serial = len(self.calls)
        return ExecutionResult(session_id=f"session-{serial}", text=f"reply {serial}", fell_back=False)


class _FailOnceAdapter:
    """Fails one named seat on its first turn, then answers everyone."""

    def __init__(self, fail_name: str) -> None:
        self.name = "codex"
        self.fail_name = fail_name
        self.failed = False
        self.calls: list[str] = []
        self.prompts: list[str] = []

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        speaker = _speaker(request.prompt)
        self.calls.append(speaker)
        self.prompts.append(request.prompt)
        if speaker == self.fail_name and not self.failed:
            self.failed = True
            raise BackendError(f"{speaker} failed")
        return ExecutionResult(
            session_id=f"sess-{speaker}",
            text=f"{speaker} ok",
            fell_back=False,
        )


async def _yield_until_blocked(task: asyncio.Task[object]) -> None:
    """Let ``task`` reach the room lock while another caller holds it."""

    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()


@pytest.mark.asyncio
async def test_concurrent_advances_of_one_room_do_not_duplicate_a_round(tmp_path: Path) -> None:
    adapter = _HoldAdapter()
    engine, _adapters = make_engine(tmp_path, {"codex": adapter})
    created = await engine.create_room(
        topic="One seat",
        rule="rounds",
        seats=[_agent("skeptic")],
        max_rounds=1,
    )
    room_id = created["room_id"]
    first = asyncio.create_task(engine.advance_room(room_id))
    await adapter.reached.wait()
    second = asyncio.create_task(engine.advance_room(room_id))
    await _yield_until_blocked(second)
    assert adapter.max_inflight == 1
    assert len(adapter.calls) == 1
    adapter.release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    successes = [item for item in results if isinstance(item, dict)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], ValueError)
    assert "closed" in str(failures[0])
    assert successes[0]["rounds_completed"] == 1
    assert successes[0]["status"] == "closed"
    view = await engine.read_room(room_id)
    agent_messages = [message for message in view["messages"] if message["role"] == "agent"]
    assert len(agent_messages) == 1
    assert agent_messages[0]["round_number"] == 1
    assert agent_messages[0]["sender"] == "skeptic"
    assert view["room"]["rounds_completed"] == 1
    assert view["room"]["status"] == "closed"
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_post_message_advance_is_serialized_with_another_advance(tmp_path: Path) -> None:
    adapter = _HoldAdapter()
    engine, _adapters = make_engine(tmp_path, {"codex": adapter})
    created = await engine.create_room(
        topic="Posted advance",
        rule="rounds",
        seats=[_agent("skeptic")],
        max_rounds=1,
    )
    room_id = created["room_id"]
    posted = asyncio.create_task(engine.post_message(room_id, "human", "SEED", advance=True))
    await adapter.reached.wait()
    other = asyncio.create_task(engine.advance_room(room_id))
    await _yield_until_blocked(other)
    assert adapter.max_inflight == 1
    adapter.release.set()
    results = await asyncio.gather(posted, other, return_exceptions=True)
    successes = [item for item in results if isinstance(item, dict)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(successes) == 1
    assert successes[0]["status"] == "closed"
    assert len(failures) == 1
    assert isinstance(failures[0], ValueError)
    view = await engine.read_room(room_id)
    agent_messages = [message for message in view["messages"] if message["role"] == "agent"]
    assert [message["sender"] for message in agent_messages] == ["skeptic"]
    assert agent_messages[0]["round_number"] == 1
    assert view["room"]["rounds_completed"] == 1
    assert view["room"]["status"] == "closed"
    assert any(message["content"] == "SEED" for message in view["messages"])


@pytest.mark.asyncio
async def test_close_during_advance_leaves_the_room_closed(tmp_path: Path) -> None:
    adapter = _HoldAdapter()
    engine, _adapters = make_engine(tmp_path, {"codex": adapter})
    created = await engine.create_room(
        topic="Close race",
        rule="rounds",
        seats=[_agent("skeptic")],
    )
    room_id = created["room_id"]
    advance = asyncio.create_task(engine.advance_room(room_id))
    await adapter.reached.wait()
    close = asyncio.create_task(engine.close_room(room_id))
    await _yield_until_blocked(close)
    adapter.release.set()
    advance_result, close_result = await asyncio.gather(advance, close)
    assert close_result["status"] == "closed"
    assert close_result["pruned"] is False
    view = await engine.read_room(room_id)
    assert view["room"]["status"] == "closed"
    assert any(message["role"] == "agent" for message in view["messages"])
    assert advance_result["messages"]
    follow_up = await engine.read_room(room_id)
    assert follow_up["room"]["status"] == "closed"


@pytest.mark.asyncio
async def test_different_rooms_advance_concurrently(tmp_path: Path) -> None:
    adapter = _HoldAdapter(release_after=2)
    engine, _adapters = make_engine(tmp_path, {"codex": adapter})
    first = await engine.create_room(topic="Room A", rule="rounds", seats=[_agent("skeptic")])
    second = await engine.create_room(topic="Room B", rule="rounds", seats=[_agent("advocate")])
    tasks = asyncio.gather(
        engine.advance_room(first["room_id"]),
        engine.advance_room(second["room_id"]),
    )
    await asyncio.wait_for(adapter.reached.wait(), timeout=2)
    assert adapter.max_inflight >= 2
    adapter.release.set()
    results = await asyncio.wait_for(tasks, timeout=2)
    assert results[0]["rounds_completed"] == 1
    assert results[1]["rounds_completed"] == 1
    assert adapter.max_inflight >= 2


@pytest.mark.asyncio
async def test_sequential_round_resumes_at_the_failed_seat(tmp_path: Path) -> None:
    adapter = _FailOnceAdapter("advocate")
    engine, _adapters = make_engine(tmp_path, {"codex": adapter})
    created = await engine.create_room(
        topic="Partial round",
        rule="rounds",
        seats=[_agent("skeptic"), _agent("advocate")],
        max_rounds=1,
        rounds_mode="sequential",
    )
    room_id = created["room_id"]
    with pytest.raises(BackendError, match="advocate failed"):
        await engine.advance_room(room_id)

    failed = await engine.read_room(room_id)
    agent_messages = [message for message in failed["messages"] if message["role"] == "agent"]
    assert [message["sender"] for message in agent_messages] == ["skeptic"]
    assert agent_messages[0]["round_number"] == 1
    assert agent_messages[0]["content"] == "skeptic ok"
    assert failed["room"]["rounds_completed"] == 0
    assert failed["room"]["round_cursor"] == 1
    assert failed["room"]["status"] == "active"
    roster = {seat["name"]: seat for seat in failed["roster"]}
    assert roster["skeptic"]["session_id"] == "sess-skeptic"
    assert roster["advocate"]["session_id"] is None
    assert adapter.calls == ["skeptic", "advocate"]

    resumed = await engine.advance_room(room_id)
    assert resumed["status"] == "closed"
    assert resumed["rounds_completed"] == 1
    assert [message["sender"] for message in resumed["messages"]] == ["advocate"]
    assert resumed["messages"][0]["round_number"] == 1

    finished = await engine.read_room(room_id)
    finished_agents = [message for message in finished["messages"] if message["role"] == "agent"]
    assert [message["sender"] for message in finished_agents] == ["skeptic", "advocate"]
    assert [message["content"] for message in finished_agents] == ["skeptic ok", "advocate ok"]
    assert [message["round_number"] for message in finished_agents] == [1, 1]
    assert finished["room"]["rounds_completed"] == 1
    assert finished["room"]["round_cursor"] == 0
    assert finished["room"]["status"] == "closed"
    assert adapter.calls == ["skeptic", "advocate", "advocate"]
    finished_roster = {seat["name"]: seat for seat in finished["roster"]}
    assert finished_roster["skeptic"]["session_id"] == "sess-skeptic"
    assert finished_roster["advocate"]["session_id"] == "sess-advocate"
    assert "skeptic ok" in adapter.prompts[-1]
    assert adapter.prompts[-1].count("skeptic ok") == 1


class _SeatTimingAdapter:
    """Lets one named seat finish immediately while another seat stays blocked."""

    def __init__(self, hold_name: str, fail_name: str | None = None) -> None:
        self.name = "codex"
        self.hold_name = hold_name
        self.fail_name = fail_name
        self.calls: list[str] = []
        self.hold_started = asyncio.Event()
        self.release = asyncio.Event()
        self.fast_finished = asyncio.Event()

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        speaker = _speaker(request.prompt)
        self.calls.append(speaker)
        if speaker == self.hold_name:
            self.hold_started.set()
            await self.release.wait()
        if speaker == self.fail_name:
            raise BackendError(f"{speaker} failed")
        if speaker != self.hold_name:
            self.fast_finished.set()
        return ExecutionResult(
            session_id=f"sess-{speaker}",
            text=f"{speaker} done",
            fell_back=False,
        )


def _write_grokbot_agent(tmp_path: Path, name: str = "remote") -> str:
    write_agent(
        tmp_path / "global-agents",
        {
            "name": name,
            "backend": "grokbot",
            "webhook_url": "https://example.invalid/hook",
            "instructions": f"{name} instructions",
        },
    )
    return name


@pytest.mark.asyncio
async def test_parallel_round_commits_each_seat_as_it_finishes(tmp_path: Path) -> None:
    adapter = _SeatTimingAdapter(hold_name="advocate")
    engine, _adapters = make_engine(tmp_path, {"codex": adapter})
    created = await engine.create_room(
        topic="Immediate commits",
        rule="rounds",
        seats=[_agent("skeptic"), _agent("advocate")],
        rounds_mode="parallel",
    )
    room_id = created["room_id"]
    advance = asyncio.create_task(engine.advance_room(room_id))
    await adapter.hold_started.wait()
    await adapter.fast_finished.wait()
    agent_messages: list[dict[str, object]] = []
    for _ in range(50):
        snapshot = await engine.read_room(room_id)
        agent_messages = [message for message in snapshot["messages"] if message["role"] == "agent"]
        if agent_messages:
            break
        await asyncio.sleep(0.01)
    assert [message["sender"] for message in agent_messages] == ["skeptic"]
    assert agent_messages[0]["content"] == "skeptic done"
    adapter.release.set()
    result = await advance
    assert result["status"] == "waiting_for_human"
    finished = await engine.read_room(room_id)
    finished_agents = [message for message in finished["messages"] if message["role"] == "agent"]
    assert [message["sender"] for message in finished_agents] == ["skeptic", "advocate"]


@pytest.mark.asyncio
async def test_parallel_round_keeps_finished_seat_when_another_fails(tmp_path: Path) -> None:
    adapter = _SeatTimingAdapter(hold_name="advocate", fail_name="advocate")
    engine, _adapters = make_engine(tmp_path, {"codex": adapter})
    created = await engine.create_room(
        topic="Partial parallel",
        rule="open-brainstorm",
        seats=[_agent("skeptic"), _agent("advocate")],
    )
    room_id = created["room_id"]
    advance = asyncio.create_task(engine.advance_room(room_id))
    await adapter.hold_started.wait()
    await adapter.fast_finished.wait()
    agent_messages: list[dict[str, object]] = []
    for _ in range(50):
        snapshot = await engine.read_room(room_id)
        agent_messages = [message for message in snapshot["messages"] if message["role"] == "agent"]
        if agent_messages:
            break
        await asyncio.sleep(0.01)
    assert [message["sender"] for message in agent_messages] == ["skeptic"]
    adapter.release.set()
    with pytest.raises(BackendError, match="advocate failed"):
        await advance
    failed = await engine.read_room(room_id)
    kept = [message for message in failed["messages"] if message["role"] == "agent"]
    assert [message["sender"] for message in kept] == ["skeptic"]
    assert failed["room"]["rounds_completed"] == 0
    adapter.fail_name = None
    adapter.hold_name = ""
    resumed = await engine.advance_room(room_id)
    assert [message["sender"] for message in resumed["messages"]] == ["advocate"]
    assert resumed["status"] == "waiting_for_human"
    assert adapter.calls.count("skeptic") == 1
    assert adapter.calls.count("advocate") == 2


class _LapDispatcher:
    """Records wake payloads without HTTP or live model invocations."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def wake(self, payload: dict, target: object) -> None:
        self.payloads.append(payload)

    async def reply(self, engine: SymposiaEngine, index: int) -> None:
        payload = self.payloads[index]
        await engine.accept_callback_reply(
            room_id=payload["room_id"],
            seat_id=payload["seat_id"],
            turn_id=payload["turn_id"],
            token=payload["reply_token"],
            content="synthetic remote reply",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "roster, expected, remote_count, local_count, status",
    [
        (["remote-a", "remote-b"], ["remote-a", "remote-b"], 2, 0, "active"),
        (["local", "remote-a"], ["local", "remote-a"], 1, 1, "active"),
        (["remote-a", "local"], ["remote-a", "local"], 1, 1, "active"),
        (
            ["remote-a", "remote-b", "human"],
            ["remote-a", "remote-b"],
            2,
            0,
            "waiting_for_human",
        ),
        (
            ["remote-a", "local", "remote-b"],
            ["remote-a", "local", "remote-b"],
            2,
            1,
            "active",
        ),
    ],
)
async def test_turn_based_async_callbacks_finish_one_original_lap(
    tmp_path: Path,
    roster: list[str],
    expected: list[str],
    remote_count: int,
    local_count: int,
    status: str,
) -> None:
    engine, adapters = make_engine(tmp_path)
    dispatcher = _LapDispatcher()
    for name in ("remote-a", "remote-b"):
        _write_grokbot_agent(tmp_path, name)

    def enable_remote(current: SymposiaEngine) -> None:
        current.allow_grokbot = True
        current.grokbot_dispatcher = dispatcher
        current.public_url = "https://example.invalid"

    enable_remote(engine)
    created = await engine.create_room(
        topic="One lap",
        rule="turn-based",
        seats=[_agent(name) if name == "local" else name for name in roster],
    )
    room_id = created["room_id"]
    first = await engine.advance_room(room_id)
    assert first["status"] == "waiting_for_agent"
    for index in range(remote_count):
        assert len(dispatcher.payloads) == index + 1
        # Both callback consumption and continuation must survive reopening SQLite.
        await dispatcher.reply(engine, index)
        with pytest.raises(PendingTurnError, match="completed"):
            await dispatcher.reply(engine, index)
        engine.storage.close()
        engine, _ = make_engine(tmp_path, adapters)
        enable_remote(engine)
        result = await engine.auto_advance_after_callback(room_id)
        assert result is not None

    view = await engine.read_room(room_id)
    assert view["room"]["status"] == status
    assert [m["sender"] for m in view["messages"]] == expected
    assert len(dispatcher.payloads) == remote_count
    assert len(adapters["codex"].calls) == local_count
    assert not engine.storage.list_pending_turns(room_id)
    assert view["next_speaker"]["name"] == ("human" if status == "waiting_for_human" else roster[0])
    if status == "waiting_for_human":
        assert (await engine.advance_room(room_id))["status"] == "waiting_for_human"
        assert len(dispatcher.payloads) == remote_count
        await engine.post_message(room_id, "human", "again")
    # Only an explicit next advance may start another lap.
    following = await engine.advance_room(room_id)
    assert following["status"] == "waiting_for_agent"
    assert len(dispatcher.payloads) == remote_count + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "roster, rounds, use_auto",
    [
        (["remote-a", "local-a", "local-b"], 1, False),
        (["local-a", "remote-a", "local-b"], 1, True),
        (["local-a", "local-b", "remote-a"], 1, False),
        (["remote-a", "local-a", "remote-b"], 2, True),
        (["remote-a", "remote-b", "local-a"], 2, False),
    ],
)
async def test_sequential_rounds_consume_each_remote_callback_once(
    tmp_path: Path, roster: list[str], rounds: int, use_auto: bool,
) -> None:
    engine, adapters = make_engine(tmp_path)
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    specs = [
        _write_grokbot_agent(tmp_path, name) if name.startswith("remote") else _agent(name)
        for name in roster
    ]
    room_id = (await engine.create_room(
        "Sequential remote rounds", "rounds", specs, rounds_mode="sequential",
    ))["room_id"]
    assert (await engine.advance_room(room_id, rounds=rounds))["status"] == "waiting_for_agent"
    remote_count = sum(name.startswith("remote") for name in roster)
    for index in range(rounds * remote_count):
        assert len(dispatcher.payloads) == index + 1
        # A concurrent advance must not issue another pending remote turn.
        assert (await engine.advance_room(room_id))["status"] == "waiting_for_agent"
        assert len(dispatcher.payloads) == index + 1
        await dispatcher.reply(engine, index)
        with pytest.raises(PendingTurnError, match="completed"):
            await dispatcher.reply(engine, index)
        # Reopening the store also exercises the persisted cursor/turn state.
        engine.storage.close()
        engine, _ = make_engine(tmp_path, adapters)
        engine.allow_grokbot = True
        engine.grokbot_dispatcher = dispatcher
        engine.public_url = "https://example.invalid"
        result = (await engine.auto_advance_after_callback(room_id) if use_auto
                  else await engine.advance_room(room_id))
        assert result is not None
        if index + 1 == rounds * remote_count:
            assert result["status"] == "waiting_for_human"
    view = await engine.read_room(room_id)
    assert view["room"]["rounds_completed"] == rounds
    assert view["room"]["round_cursor"] == 0
    assert [(m["sender"], m["round_number"]) for m in view["messages"]] == [
        (name, number) for number in range(1, rounds + 1) for name in roster
    ]
    assert len(dispatcher.payloads) == rounds * remote_count
    assert len(adapters["codex"].calls) == rounds * (len(roster) - remote_count)
    assert not engine.storage.list_pending_turns(room_id)


@pytest.mark.asyncio
async def test_sequential_expired_remote_is_retried_without_replaying_local_seat(
    tmp_path: Path,
) -> None:
    engine, adapters = make_engine(tmp_path)
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (await engine.create_room(
        "Retry one remote", "rounds", [_agent("local"), remote],
        rounds_mode="sequential", max_rounds=1,
    ))["room_id"]
    await engine.advance_room(room_id)
    engine.storage.expire_pending_turns(room_id, force=True)
    assert (await engine.advance_room(room_id))["status"] == "waiting_for_agent"
    assert len(dispatcher.payloads) == 2
    assert dispatcher.payloads[0]["turn_id"] != dispatcher.payloads[1]["turn_id"]
    with pytest.raises(PendingTurnError, match="expired"):
        await dispatcher.reply(engine, 0)
    await dispatcher.reply(engine, 1)
    result = await engine.auto_advance_after_callback(room_id)
    assert result is not None and result["status"] == "closed"
    assert result["rounds_completed"] == 1
    assert len(dispatcher.payloads) == 2
    assert len(adapters["codex"].calls) == 1
    assert [(m["sender"], m["round_number"]) for m in
            (await engine.read_room(room_id))["messages"]] == [("local", 1), (remote, 1)]


@pytest.mark.asyncio
async def test_sequential_failed_dispatch_is_not_a_completed_callback(tmp_path: Path) -> None:
    from symposia.grokbot import GrokBotDispatchError

    class FailOnceDispatcher(_LapDispatcher):
        async def wake(self, payload: dict, target: object) -> None:
            await super().wake(payload, target)
            if len(self.payloads) == 1:
                raise RuntimeError("synthetic dispatch failure")

    engine, adapters = make_engine(tmp_path)
    dispatcher = FailOnceDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (await engine.create_room(
        "Retry failed dispatch", "rounds", [_agent("local"), remote],
        rounds_mode="sequential", max_rounds=1,
    ))["room_id"]
    with pytest.raises(GrokBotDispatchError, match="synthetic dispatch failure"):
        await engine.advance_room(room_id)
    assert len(engine.storage.list_pending_turns(room_id, status="failed")) == 1
    assert (await engine.advance_room(room_id))["status"] == "waiting_for_agent"
    assert len(dispatcher.payloads) == 2
    with pytest.raises(PendingTurnError, match="failed"):
        await dispatcher.reply(engine, 0)
    await dispatcher.reply(engine, 1)
    result = await engine.advance_room(room_id)
    assert result["status"] == "closed" and result["rounds_completed"] == 1
    assert len(dispatcher.payloads) == 2
    assert len(adapters["codex"].calls) == 1
    assert [m["sender"] for m in (await engine.read_room(room_id))["messages"]] == ["local", remote]


@pytest.mark.asyncio
async def test_sequential_local_failure_after_callback_does_not_redispatch_remote(
    tmp_path: Path,
) -> None:
    adapter = _FailOnceAdapter("last")
    engine, _ = make_engine(tmp_path, {"codex": adapter})
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (await engine.create_room(
        "One round", "rounds", [_agent("first"), remote, _agent("last")],
        rounds_mode="sequential", max_rounds=1,
    ))["room_id"]
    await engine.advance_room(room_id)
    await dispatcher.reply(engine, 0)
    assert await engine.auto_advance_after_callback(room_id) is None
    failed = await engine.read_room(room_id)
    assert failed["room"]["status"] == "waiting_for_human"
    assert failed["room"]["round_cursor"] == 2
    assert "last failed" in failed["room"]["last_error"]
    assert len(dispatcher.payloads) == 1
    resumed = await engine.advance_room(room_id)
    assert resumed["status"] == "closed"
    assert resumed["rounds_completed"] == 1
    assert adapter.calls == ["first", "last", "last"]
    assert len(dispatcher.payloads) == 1
    assert [m["sender"] for m in (await engine.read_room(room_id))["messages"]
            if m["role"] == "agent"] == ["first", remote, "last"]


@pytest.mark.asyncio
async def test_turn_based_delayed_auto_advance_does_not_start_an_extra_lap(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (await engine.create_room("One lap", "turn-based", [remote, _agent("local")]))["room_id"]
    await engine.advance_room(room_id)
    await dispatcher.reply(engine, 0)
    # Explicit advance wins the room lease before the callback's background task.
    settled = await engine.advance_room(room_id)
    assert settled["status"] == "active"
    assert len(adapters["codex"].calls) == 1
    await engine.auto_advance_after_callback(room_id)
    assert len(dispatcher.payloads) == 1
    assert [m["sender"] for m in (await engine.read_room(room_id))["messages"]] == [remote, "local"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule, rounds_mode, post_before_delayed_task",
    [
        ("rounds", "parallel", False),
        ("open-brainstorm", "parallel", False),
        ("rounds", "parallel", True),
    ],
)
async def test_delayed_callback_cannot_start_an_unrequested_round(
    tmp_path: Path, rule: str, rounds_mode: str, post_before_delayed_task: bool,
) -> None:
    engine, adapters = make_engine(tmp_path)
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (await engine.create_room(
        "Exactly one round", rule, [_agent("local"), remote], rounds_mode=rounds_mode,
    ))["room_id"]

    first = await engine.advance_room(room_id)
    assert first["status"] == "waiting_for_agent"
    await dispatcher.reply(engine, 0)
    # Manual settlement wins the lease before HTTP's delayed background task.
    settled = await engine.advance_room(room_id)
    assert settled["status"] == "waiting_for_human"
    assert settled["rounds_completed"] == 1
    if post_before_delayed_task:
        await engine.post_message(room_id, "human", "Interim context", advance=False)
    before = await engine.read_room(room_id)
    assert len(dispatcher.payloads) == len(adapters["codex"].calls) == 1

    result = await engine.auto_advance_after_callback(room_id)
    assert result is None
    assert await engine.read_room(room_id) == before
    assert len(dispatcher.payloads) == len(adapters["codex"].calls) == 1
    assert engine.storage.list_pending_turns(room_id) == []

    # Explicitly advancing again remains possible, and that round's callback
    # must still settle normally without an explicit manual advance.
    second = await engine.advance_room(room_id)
    assert second["status"] == "waiting_for_agent"
    assert len(dispatcher.payloads) == len(adapters["codex"].calls) == 2
    await dispatcher.reply(engine, 1)
    completed = await engine.auto_advance_after_callback(room_id)
    assert completed is not None
    assert completed["status"] == "waiting_for_human"
    assert completed["rounds_completed"] == 2
    assert len(dispatcher.payloads) == len(adapters["codex"].calls) == 2


@pytest.mark.asyncio
async def test_turn_based_expired_remote_turn_retries_within_original_lap(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (await engine.create_room("One lap", "turn-based", [_agent("local"), remote]))["room_id"]
    await engine.advance_room(room_id)
    engine.storage.expire_pending_turns(room_id, force=True)
    await engine.advance_room(room_id)
    assert len(dispatcher.payloads) == 2
    assert dispatcher.payloads[0]["turn_id"] != dispatcher.payloads[1]["turn_id"]
    with pytest.raises(PendingTurnError, match="expired"):
        await dispatcher.reply(engine, 0)
    await dispatcher.reply(engine, 1)
    settled = await engine.auto_advance_after_callback(room_id)
    assert settled is not None and settled["status"] == "active"
    assert len(dispatcher.payloads) == 2
    assert len(adapters["codex"].calls) == 1
    assert [m["sender"] for m in (await engine.read_room(room_id))["messages"]] == ["local", remote]


@pytest.mark.asyncio
async def test_turn_based_cli_failure_after_callback_keeps_lap_boundary(tmp_path: Path) -> None:
    adapter = _FailOnceAdapter("last")
    engine, _ = make_engine(tmp_path, {"codex": adapter})
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (
        await engine.create_room("One lap", "turn-based", [_agent("first"), remote, _agent("last")])
    )["room_id"]
    await engine.advance_room(room_id)
    await dispatcher.reply(engine, 0)
    assert await engine.auto_advance_after_callback(room_id) is None
    failed = await engine.read_room(room_id)
    assert failed["room"]["status"] == "waiting_for_human"
    assert "last failed" in failed["room"]["last_error"]
    assert [seat["name"] for seat in failed["pending_speakers"]] == ["last"]
    resumed = await engine.advance_room(room_id)
    assert resumed["status"] == "active"
    assert [m["sender"] for m in resumed["messages"]] == ["last"]
    assert len(dispatcher.payloads) == 1
    assert adapter.calls == ["first", "last", "last"]
    assert resumed["next_speaker"]["name"] == "first"


@pytest.mark.asyncio
async def test_turn_based_legacy_pending_turn_stops_at_unknown_boundary(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    dispatcher = _LapDispatcher()
    engine.allow_grokbot = True
    engine.grokbot_dispatcher = dispatcher
    engine.public_url = "https://example.invalid"
    remote = _write_grokbot_agent(tmp_path)
    room_id = (await engine.create_room("One lap", "turn-based", [_agent("local"), remote]))["room_id"]
    await engine.advance_room(room_id)
    # Existing v3 DBs had cursor=0 for turn-based rooms even mid-lap.
    engine.storage.update_room(room_id, round_cursor=0)
    await dispatcher.reply(engine, 0)
    settled = await engine.auto_advance_after_callback(room_id)
    assert settled is not None and settled["status"] == "active"
    assert len(dispatcher.payloads) == 1
    assert len(adapters["codex"].calls) == 1
    assert [m["sender"] for m in (await engine.read_room(room_id))["messages"]] == ["local", remote]


@pytest.mark.asyncio
async def test_waiting_for_agent_is_idempotent_until_pending_turns_resolve(tmp_path: Path) -> None:
    engine, adapters = make_engine(tmp_path)
    engine.allow_grokbot = True
    remote_name = _write_grokbot_agent(tmp_path)
    created = await engine.create_room(
        topic="Remote seat",
        rule="rounds",
        seats=[_agent("skeptic"), remote_name],
        rounds_mode="parallel",
    )
    room_id = created["room_id"]
    first = await engine.advance_room(room_id)
    assert first["status"] == "waiting_for_agent"
    assert [seat["name"] for seat in first["pending_speakers"]] == ["remote"]
    assert [message["sender"] for message in first["messages"]] == ["skeptic"]
    assert len(adapters["codex"].calls) == 1
    pending = engine.storage.list_pending_turns(room_id)
    assert len(pending) == 1
    turn = pending[0]

    overlapping = await asyncio.gather(
        engine.advance_room(room_id),
        engine.advance_room(room_id),
    )
    for payload in overlapping:
        assert payload["status"] == "waiting_for_agent"
        assert payload["messages"] == []
        assert [seat["name"] for seat in payload["pending_speakers"]] == ["remote"]
    assert len(adapters["codex"].calls) == 1
    assert len(engine.storage.list_pending_turns(room_id)) == 1
    view = await engine.read_room(room_id)
    assert view["room"]["status"] == "waiting_for_agent"
    assert [seat["name"] for seat in view["pending_speakers"]] == ["remote"]

    remote = next(seat for seat in engine.storage.list_seats(room_id) if seat.name == "remote")
    engine.storage.add_message(
        room_id=room_id,
        seat_id=remote.id,
        sender="remote",
        role="agent",
        content="remote done",
        round_number=1,
    )
    engine.storage.consume_pending_turn(
        room_id=room_id,
        seat_id=remote.id,
        turn_id=turn.turn_id,
        token_hash=turn.token_hash,
    )
    settled = await engine.advance_room(room_id)
    assert settled["status"] == "waiting_for_human"
    assert settled["rounds_completed"] == 1
    assert settled["pending_speakers"]
    finished = await engine.read_room(room_id)
    assert finished["room"]["status"] == "waiting_for_human"
    agent_messages = [message for message in finished["messages"] if message["role"] == "agent"]
    assert [message["sender"] for message in agent_messages] == ["skeptic", "remote"]
    assert engine.storage.list_pending_turns(room_id) == []


@pytest.mark.asyncio
async def test_stdio_and_second_opinion_reject_grokbot_seats(tmp_path: Path) -> None:
    engine, _adapters = make_engine(tmp_path)
    remote_name = _write_grokbot_agent(tmp_path)
    with pytest.raises(ValueError, match="stdio"):
        await engine.create_room(
            topic="No remote",
            rule="rounds",
            seats=[remote_name],
        )
    with pytest.raises(ValueError, match="second_opinion"):
        await engine.second_opinion(prompt="Ask remote", seats=[remote_name])
    allowed, _adapters = make_engine(tmp_path / "http")
    allowed.allow_grokbot = True
    _write_grokbot_agent(tmp_path / "http")
    with pytest.raises(ValueError, match="second_opinion"):
        await allowed.second_opinion(prompt="Ask remote", seats=[remote_name])


@pytest.mark.asyncio
async def test_cross_connection_advances_share_the_room_lease(tmp_path: Path) -> None:
    adapter = _HoldAdapter()
    db_path = tmp_path / "symposia.db"
    registry = AgentRegistry(global_dir=tmp_path / "g", repo_dir=tmp_path / "r", discover=False)
    engine_a = SymposiaEngine(
        storage=Storage(db_path),
        registry=registry,
        adapters={"codex": adapter},
    )
    engine_b = SymposiaEngine(
        storage=Storage(db_path),
        registry=registry,
        adapters={"codex": adapter},
    )
    created = await engine_a.create_room(
        topic="Shared db",
        rule="rounds",
        seats=[_agent("skeptic")],
        max_rounds=1,
    )
    room_id = created["room_id"]
    first = asyncio.create_task(engine_a.advance_room(room_id))
    await adapter.reached.wait()
    second = asyncio.create_task(engine_b.advance_room(room_id))
    await _yield_until_blocked(second)
    assert adapter.max_inflight == 1
    adapter.release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    successes = [item for item in results if isinstance(item, dict)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], ValueError)
    view = await engine_a.read_room(room_id)
    agent_messages = [message for message in view["messages"] if message["role"] == "agent"]
    assert len(agent_messages) == 1


def test_engine_module_is_transport_agnostic() -> None:
    source = Path(__file__).resolve().parents[1].joinpath("src/symposia/engine.py").read_text(encoding="utf-8")
    assert "mcp" not in source
    assert "SymposiaEngine" in source
    assert "_room_locks" not in source
