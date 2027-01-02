"""Room and turn engine.

This class is deliberately independent of MCP. A stdio server, and any later
transport, calls these methods and does not reimplement room rules.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any, Mapping

from symposia.adapters.base import BackendAdapter, BackendError, ExecutionRequest, ExecutionResult
from symposia.agents import AgentRegistry, SeatDraft, resolve_seat
from symposia.grokbot import (
    GrokBotDispatchError,
    GrokBotDispatcher,
    build_wake_payload,
    grokbot_target_for,
)
from symposia.models import (
    GROKBOT_BACKEND,
    ROUND_RULES,
    ROUNDS_MODES,
    RULES,
    STATUSES,
    Message,
    Room,
    Seat,
    is_invokable,
    message_to_dict,
    room_to_dict,
    seat_to_dict,
    speaker_brief,
)
from symposia.prompts import delta_prompt, fresh_prompt
from symposia.storage import DEFAULT_LEASE_TTL_SECONDS, TURN_TTL_SECONDS, PendingTurnError, Storage

_LEASE_POLL_SECONDS = 0.05


class SymposiaEngine:
    def __init__(
        self,
        storage: Storage,
        registry: AgentRegistry,
        adapters: Mapping[str, BackendAdapter],
        *,
        allow_grokbot: bool = False,
        lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
        grokbot_dispatcher: GrokBotDispatcher | None = None,
        public_url: str | None = None,
        turn_ttl_seconds: float = TURN_TTL_SECONDS,
        persist_cli_failures: bool = False,
    ) -> None:
        self.storage = storage
        self.registry = registry
        self.adapters = dict(adapters)
        self.allow_grokbot = allow_grokbot
        self.lease_ttl_seconds = lease_ttl_seconds
        self.grokbot_dispatcher = grokbot_dispatcher
        self.public_url = public_url
        self.turn_ttl_seconds = turn_ttl_seconds
        self.persist_cli_failures = persist_cli_failures

    async def create_room(
        self,
        topic: str,
        rule: str,
        seats: list[Any],
        max_rounds: int | None = None,
        temporary: bool = False,
        rounds_mode: str = "sequential",
    ) -> dict[str, Any]:
        topic = _required_text(topic, "topic")
        if rule not in RULES:
            raise ValueError(f"Unsupported room rule {rule!r}")
        if rounds_mode not in ROUNDS_MODES:
            raise ValueError(f"Unsupported rounds_mode {rounds_mode!r}")
        max_rounds = _optional_positive(max_rounds, "max_rounds")
        if not isinstance(temporary, bool):
            raise ValueError("temporary must be a boolean")
        drafts = self._resolve_seats(seats)
        self._reject_unavailable_backends(drafts, one_shot=False)
        if rule == "turn-based":
            status = "active" if is_invokable(drafts[0]) else "waiting_for_human"
        else:
            status = "active"
        room = self.storage.create_room(
            room_id=str(uuid.uuid4()),
            topic=topic,
            rule=rule,
            status=status,
            max_rounds=max_rounds,
            rounds_mode=rounds_mode,
            temporary=temporary,
            seats=[_seat_row(draft, index) for index, draft in enumerate(drafts)],
        )
        return self._room_view(room)

    async def second_opinion(
        self,
        prompt: str,
        seats: list[Any],
        context: str | None = None,
    ) -> dict[str, Any]:
        prompt = _required_text(prompt, "prompt")
        drafts = self._resolve_seats(seats)
        self._reject_unavailable_backends(drafts, one_shot=True)
        if not any(is_invokable(draft) for draft in drafts):
            raise ValueError("second_opinion needs at least one automated seat")
        created = await self.create_room(
            topic=prompt,
            rule="second-opinion",
            seats=seats,
            temporary=True,
            rounds_mode="parallel",
        )
        room_id = created["room_id"]
        async with self._room_guard(room_id):
            try:
                if context is not None and context.strip():
                    self.storage.add_message(
                        room_id=room_id,
                        seat_id=None,
                        sender="system",
                        role="system",
                        content=context.strip(),
                        round_number=0,
                    )
                self.storage.add_message(
                    room_id=room_id,
                    seat_id=None,
                    sender="human",
                    role="human",
                    content=prompt,
                    round_number=0,
                )
                advanced = await self._advance_locked(room_id, None)
            except Exception:
                with contextlib.suppress(Exception):
                    self.storage.close_room(room_id)
                raise
        responses = []
        roster = {seat["id"]: seat for seat in created["roster"]}
        for message in advanced["messages"]:
            seat = roster.get(message["seat_id"], {})
            responses.append(
                {
                    "seat_id": message["seat_id"],
                    "name": message["sender"],
                    "kind": message["role"],
                    "backend": seat.get("backend"),
                    "message_id": message["id"],
                    "content": message["content"],
                    "round_number": message["round_number"],
                }
            )
        return {
            "room_id": room_id,
            "responses": responses,
            "status": advanced["status"],
        }

    async def post_message(
        self,
        room_id: str,
        sender: str,
        content: str,
        advance: bool = False,
    ) -> dict[str, Any]:
        sender = _required_text(sender, "sender")
        content = _required_text(content, "content")
        if not isinstance(advance, bool):
            raise ValueError("advance must be a boolean")
        room_id = self._canonical_room_id(room_id)
        async with self._room_guard(room_id):
            room = self._require_open(room_id)
            seats = self.storage.list_seats(room.id)
            seat = next((item for item in seats if item.name == sender), None)
            if seat is not None:
                role = seat.kind
                seat_id = seat.id
            elif sender == "system":
                role = "system"
                seat_id = None
            else:
                role = "human"
                seat_id = None
            round_number = room.rounds_completed if room.rule in ROUND_RULES else None
            message = self.storage.add_message(
                room_id=room.id,
                seat_id=seat_id,
                sender=sender,
                role=role,
                content=content,
                round_number=round_number,
            )
            room = self._after_post(room, seats, seat)
            payload: dict[str, Any] = {
                "message_id": message.id,
                "status": room.status,
                "next_speaker": self._next_speaker(room),
                "pending_speakers": [speaker_brief(item) for item in self._pending_seats(room)],
                "messages": [],
            }
            if advance:
                advanced = await self._advance_locked(room.id, None)
                payload["status"] = advanced["status"]
                payload["next_speaker"] = advanced["next_speaker"]
                payload["pending_speakers"] = advanced["pending_speakers"]
                payload["messages"] = advanced["messages"]
            return payload

    async def advance_room(self, room_id: str, rounds: int | None = None) -> dict[str, Any]:
        if rounds is not None:
            rounds = _optional_positive(rounds, "rounds")
        room_id = self._canonical_room_id(room_id)
        async with self._room_guard(room_id):
            return await self._advance_locked(room_id, rounds)

    async def _advance_locked(self, room_id: str, rounds: int | None) -> dict[str, Any]:
        room = self._require_open(room_id)
        self._reject_unavailable_backends(self.storage.list_seats(room.id), one_shot=False)
        self.storage.expire_pending_turns(room.id)
        pending = self.storage.list_pending_turns(room.id)
        if pending:
            room = self._write_room(room.id, status="waiting_for_agent")
            return self._advance_payload(room, [])
        if room.last_error:
            room = self._write_room(room.id, last_error=None)
        try:
            if room.status == "waiting_for_agent":
                settled, room, remaining = await self._settle_waiting_for_agent(room)
                if room.status == "waiting_for_agent" or room.status == "closed":
                    return self._advance_payload(room, settled)
                if remaining > 0 and room.rule == "rounds":
                    produced, room = await self._advance_rounds(room, remaining)
                    return self._advance_payload(room, [*settled, *produced])
                return self._advance_payload(room, settled)
            if room.rule == "turn-based":
                produced, room = await self._advance_turn_based(room)
            elif room.rule == "rounds":
                produced, room = await self._advance_rounds(room, rounds)
            elif room.rule in {"open-brainstorm", "second-opinion"}:
                produced, room = await self._advance_burst(room)
            else:
                raise ValueError(f"Unsupported room rule {room.rule!r}")
        except Exception as exc:
            if self.persist_cli_failures:
                room = self._persist_advance_failure(room.id, exc)
                return self._advance_payload(room, [])
            raise
        return self._advance_payload(room, produced)

    async def read_room(self, room_id: str, since_message_id: int | None = None) -> dict[str, Any]:
        if since_message_id is not None:
            since_message_id = _non_negative(since_message_id, "since_message_id")
        room = self._require_room(room_id)
        messages = self.storage.list_messages(room.id, since_message_id)
        return {
            "room": room_to_dict(room),
            "roster": [seat_to_dict(seat) for seat in self.storage.list_seats(room.id)],
            "messages": [message_to_dict(message) for message in messages],
            "next_speaker": self._next_speaker(room),
            "pending_speakers": [speaker_brief(seat) for seat in self._pending_seats(room)],
        }

    async def list_rooms(
        self,
        status: str | None = None,
        include_temporary: bool = False,
    ) -> dict[str, Any]:
        if status is not None and status not in STATUSES:
            raise ValueError(f"Unsupported status {status!r}")
        if not isinstance(include_temporary, bool):
            raise ValueError("include_temporary must be a boolean")
        return {
            "rooms": self.storage.list_rooms(status=status, include_temporary=include_temporary)
        }

    async def list_agents(self) -> dict[str, Any]:
        agents = self.registry.load()
        defaults = self.registry.server_defaults()
        return {
            "agents": [agent.to_dict() for agent in sorted(agents.values(), key=lambda item: item.name)],
            "defaults": defaults.to_dict(),
        }

    async def close_room(self, room_id: str) -> dict[str, Any]:
        room_id = self._canonical_room_id(room_id)
        async with self._room_guard(room_id):
            self._require_room(room_id)
            return self.storage.close_room(room_id)

    @contextlib.asynccontextmanager
    async def _room_guard(self, room_id: str) -> AsyncIterator[None]:
        """Serialize mutations for one room across tasks and processes."""

        owner = uuid.uuid4().hex
        await self._acquire_room_lease(room_id, owner)
        renew = asyncio.create_task(self._renew_lease_loop(room_id, owner))
        try:
            yield
        finally:
            renew.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renew
            with contextlib.suppress(Exception):
                self.storage.release_room_lease(room_id, owner)

    async def _acquire_room_lease(self, room_id: str, owner: str) -> None:
        while True:
            try:
                lease = self.storage.try_acquire_room_lease(
                    room_id,
                    owner,
                    ttl_seconds=self.lease_ttl_seconds,
                )
            except KeyError:
                raise ValueError(f"Room not found: {room_id}") from None
            if lease is not None:
                return
            await asyncio.sleep(_LEASE_POLL_SECONDS)

    async def _renew_lease_loop(self, room_id: str, owner: str) -> None:
        interval = max(self.lease_ttl_seconds / 3, 0.05)
        while True:
            await asyncio.sleep(interval)
            self.storage.renew_room_lease(
                room_id,
                owner,
                ttl_seconds=self.lease_ttl_seconds,
            )

    def _write_room(self, room_id: str, **fields: Any) -> Room:
        """Update a room unless it was closed while this mutation waited to write."""

        current = self.storage.get_room(room_id)
        if current.status == "closed":
            return current
        return self.storage.update_room(room_id, **fields)

    def _resolve_seats(self, seats: list[Any]) -> list[SeatDraft]:
        if not isinstance(seats, list) or not seats:
            raise ValueError("seats must be a non-empty list")
        agents = self.registry.load()
        defaults = self.registry.server_defaults()
        drafts = [resolve_seat(spec, agents, defaults) for spec in seats]
        names = [draft.name for draft in drafts]
        if len(names) != len(set(names)):
            raise ValueError("Seat names must be unique in a room")
        return drafts

    def _reject_unavailable_backends(self, seats: list[Any], *, one_shot: bool) -> None:
        names = [seat.name for seat in seats if getattr(seat, "backend", None) == GROKBOT_BACKEND]
        if not names:
            return
        listed = ", ".join(names)
        if one_shot:
            raise ValueError(
                f"grokbot seats cannot be used in second_opinion because the temporary room would be orphaned: {listed}"
            )
        if not self.allow_grokbot:
            raise ValueError(
                f"grokbot seats require symposia serve; they are not available over stdio: {listed}"
            )

    def _canonical_room_id(self, room_id: str) -> str:
        if not isinstance(room_id, str) or not room_id.strip():
            raise ValueError("room_id is required")
        return room_id.strip()

    def _require_room(self, room_id: str) -> Room:
        room_id = self._canonical_room_id(room_id)
        try:
            return self.storage.get_room(room_id)
        except KeyError:
            raise ValueError(f"Room not found: {room_id}") from None

    def _require_open(self, room_id: str) -> Room:
        room = self._require_room(room_id)
        if room.status == "closed":
            raise ValueError(f"Room is closed: {room.id}")
        return room

    def _after_post(self, room: Room, seats: list[Seat], seat: Seat | None) -> Room:
        if room.rule == "turn-based" and seats and seat is not None and not is_invokable(seat):
            index = room.next_seat_index % len(seats)
            if seats[index].id == seat.id:
                next_index = (index + 1) % len(seats)
                status = "waiting_for_human" if not is_invokable(seats[next_index]) else "active"
                return self._write_room(
                    room.id,
                    status=status,
                    next_seat_index=next_index,
                )
        if room.rule in ROUND_RULES and room.status == "waiting_for_human":
            return self._write_room(room.id, status="active")
        return self._write_room(room.id)

    async def _continue_turn_based_lap(
        self,
        room: Room,
        *,
        finished_index: int,
    ) -> tuple[list[Message], Room]:
        """Consume one remote seat and continue only the original lap."""

        seats = self.storage.list_seats(room.id)
        count = len(seats)
        index = (finished_index + 1) % count
        # round_cursor is the remaining seat budget for a turn-based lap.
        # A pre-fix pending turn has cursor=0 and no known original boundary:
        # safely stop after its reply instead of guessing and replaying seats.
        remaining = max(0, room.round_cursor - 1)
        human = not is_invokable(seats[index])
        room = self._write_room(
            room.id,
            status="waiting_for_human" if human else "active",
            next_seat_index=index,
            round_cursor=0 if human else remaining,
        )
        if human or remaining == 0:
            return [], room
        return await self._advance_turn_based(room)

    async def _advance_turn_based(self, room: Room) -> tuple[list[Message], Room]:
        seats = self.storage.list_seats(room.id)
        if not seats:
            raise ValueError("Room has no seats")
        count = len(seats)
        index = room.next_seat_index % count
        produced: list[Message] = []
        # Reuse the durable per-rule room cursor (unused by turn-based rooms
        # before this fix). Start a fresh lap only if no lap is in progress.
        remaining = room.round_cursor or count
        room = self._write_room(room.id, round_cursor=remaining)
        while remaining:
            seat = self.storage.get_seat(seats[index].id)
            if not is_invokable(seat):
                room = self._write_room(
                    room.id,
                    status="waiting_for_human",
                    next_seat_index=index,
                    round_cursor=0,
                )
                return produced, room
            if _is_grokbot(seat):
                room = await self._issue_grokbot_turns(
                    room,
                    [seat],
                    round_number=None,
                    remaining_rounds=0,
                )
                return produced, room
            produced.append(await self._speak_sequential(room, seat, round_number=None))
            index = (index + 1) % count
            remaining -= 1
            room = self._write_room(
                room.id,
                status="active",
                next_seat_index=index,
                round_cursor=remaining,
            )
            if room.status == "closed":
                return produced, room
        return produced, room

    async def _advance_rounds(
        self,
        room: Room,
        rounds_override: int | None,
    ) -> tuple[list[Message], Room]:
        if room.max_rounds is not None and room.rounds_completed >= room.max_rounds:
            room = self._write_room(room.id, status="closed")
            return [], room
        count = 1 if rounds_override is None else rounds_override
        if room.max_rounds is not None:
            count = min(count, room.max_rounds - room.rounds_completed)
        seats = [seat for seat in self.storage.list_seats(room.id) if is_invokable(seat)]
        if not seats:
            raise ValueError("Room has no automated seats to run")
        produced: list[Message] = []
        completed = room.rounds_completed
        seat_ids = [seat.id for seat in seats]
        for round_offset in range(count):
            current = self.storage.get_room(room.id)
            if current.status == "closed":
                return produced, current
            round_number = completed + 1
            remaining_after = count - round_offset - 1
            if current.rounds_mode == "parallel":
                current_seats = [self.storage.get_seat(seat_id) for seat_id in seat_ids]
                step_messages, waiting = await self._run_parallel_step(
                    room,
                    current_seats,
                    round_number,
                    remaining_after,
                )
                produced.extend(step_messages)
                if waiting:
                    room = self.storage.get_room(room.id)
                    return produced, room
                completed += 1
                room = self._write_room(
                    room.id,
                    rounds_completed=completed,
                    round_cursor=0,
                    status="active",
                )
            else:
                start = current.round_cursor if round_offset == 0 else 0
                if start < 0 or start > len(seat_ids):
                    start = len(seat_ids) if start > len(seat_ids) else 0
                for index in range(start, len(seat_ids)):
                    fresh_seat = self.storage.get_seat(seat_ids[index])
                    if _is_grokbot(fresh_seat):
                        # The callback transaction commits its reply and marks
                        # the turn completed, but leaves this cursor in place.
                        # Consume that durable completion before issuing a new
                        # turn. An expired/failed turn is not a completion.
                        completed_turns = [
                            turn for turn in self.storage.list_pending_turns(room.id, status="completed")
                            if turn.seat_id == fresh_seat.id and turn.round_number == round_number
                        ]
                        if completed_turns and any(
                            message.seat_id == fresh_seat.id
                            and message.round_number == round_number
                            and message.id > turn.snapshot_message_id
                            for message in self.storage.list_messages(room.id)
                            for turn in completed_turns
                        ):
                            room = self._write_room(room.id, round_cursor=index + 1, status="active")
                            continue
                        room = self._write_room(room.id, round_cursor=index, status="active")
                        room = await self._issue_grokbot_turns(
                            room,
                            [fresh_seat],
                            round_number=round_number,
                            remaining_rounds=remaining_after,
                        )
                        return produced, room
                    produced.append(
                        await self._speak_sequential(room, fresh_seat, round_number=round_number)
                    )
                    room = self._write_room(room.id, round_cursor=index + 1, status="active")
                    if room.status == "closed":
                        return produced, room
                completed += 1
                room = self._write_room(
                    room.id,
                    rounds_completed=completed,
                    round_cursor=0,
                    status="active",
                )
            if room.status == "closed":
                return produced, room
        latest = self.storage.get_room(room.id)
        if latest.status == "closed":
            return produced, latest
        status = (
            "closed"
            if latest.max_rounds is not None and completed >= latest.max_rounds
            else "waiting_for_human"
        )
        room = self._write_room(
            room.id,
            status=status,
            rounds_completed=completed,
            round_cursor=0,
        )
        return produced, room

    async def _advance_burst(self, room: Room) -> tuple[list[Message], Room]:
        if room.max_rounds is not None and room.rounds_completed >= room.max_rounds:
            room = self._write_room(room.id, status="closed")
            return [], room
        seats = [seat for seat in self.storage.list_seats(room.id) if is_invokable(seat)]
        if not seats:
            raise ValueError("Room has no automated seats to run")
        completed = room.rounds_completed + 1
        produced, waiting = await self._run_parallel_step(room, seats, completed, 0)
        if waiting:
            return produced, self.storage.get_room(room.id)
        latest = self.storage.get_room(room.id)
        if latest.status == "closed":
            return produced, latest
        status = (
            "closed"
            if latest.max_rounds is not None and completed >= latest.max_rounds
            else "waiting_for_human"
        )
        room = self._write_room(
            room.id,
            status=status,
            rounds_completed=completed,
            round_cursor=0,
        )
        return produced, room

    async def _settle_waiting_for_agent(self, room: Room) -> tuple[list[Message], Room, int]:
        """Finish a step whose pending turns have all resolved."""

        remaining = self._remaining_rounds_from_turns(room)
        if room.rule == "turn-based":
            seats = self.storage.list_seats(room.id)
            if not seats:
                raise ValueError("Room has no seats")
            index = room.next_seat_index % len(seats)
            seat = seats[index]
            if not self._seat_spoke_after_snapshot(room, seat):
                if _is_grokbot(seat):
                    room = await self._issue_grokbot_turns(
                        room,
                        [seat],
                        round_number=None,
                        remaining_rounds=0,
                    )
                    return [], room, 0
                message = await self._speak_sequential(room, seat, round_number=None)
                next_index = (index + 1) % len(seats)
                room = self._write_room(
                    room.id,
                    status="active",
                    next_seat_index=next_index,
                    round_cursor=max(0, room.round_cursor - 1),
                )
                return [message], room, 0
            produced, room = await self._continue_turn_based_lap(room, finished_index=index)
            return produced, room, 0

        if room.rule == "rounds" and room.rounds_mode == "sequential":
            produced, room = await self._advance_rounds(room, 1 if remaining == 0 else remaining + 1)
            return produced, room, 0

        round_number = room.rounds_completed + 1
        seats = [seat for seat in self.storage.list_seats(room.id) if is_invokable(seat)]
        missing = [seat for seat in seats if not self._seat_spoke_in_round(room, seat, round_number)]
        produced: list[Message] = []
        if missing:
            step_messages, waiting = await self._run_parallel_step(
                room,
                missing,
                round_number,
                remaining,
            )
            produced.extend(step_messages)
            if waiting:
                return produced, self.storage.get_room(room.id), remaining
        completed = room.rounds_completed + 1
        latest = self.storage.get_room(room.id)
        if latest.status == "closed":
            return produced, latest, 0
        if room.rule == "rounds" and remaining > 0:
            room = self._write_room(
                room.id,
                rounds_completed=completed,
                round_cursor=0,
                status="active",
            )
            return produced, room, remaining
        status = (
            "closed"
            if latest.max_rounds is not None and completed >= latest.max_rounds
            else "waiting_for_human"
        )
        if room.rule == "rounds" and latest.max_rounds is None:
            status = "waiting_for_human"
        room = self._write_room(
            room.id,
            status=status,
            rounds_completed=completed,
            round_cursor=0,
        )
        return produced, room, 0

    async def _run_parallel_step(
        self,
        room: Room,
        seats: list[Seat],
        round_number: int | None,
        remaining_rounds: int,
    ) -> tuple[list[Message], bool]:
        local = [seat for seat in seats if not _is_grokbot(seat)]
        remote = [seat for seat in seats if _is_grokbot(seat)]
        produced: list[Message] = []
        if remote:
            await self._issue_grokbot_turns(
                room,
                remote,
                round_number=round_number,
                remaining_rounds=remaining_rounds,
            )
        if local:
            produced.extend(await self._speak_parallel(room, local, round_number))
        if remote or self.storage.list_pending_turns(room.id):
            self._write_room(room.id, status="waiting_for_agent")
            return produced, True
        return produced, False

    async def _issue_grokbot_turns(
        self,
        room: Room,
        seats: list[Seat],
        *,
        round_number: int | None,
        remaining_rounds: int,
    ) -> Room:
        messages = self.storage.list_messages(room.id)
        snapshot_id = messages[-1].id if messages else 0
        issued: list[tuple[Seat, Any, str]] = []
        for seat in seats:
            turn, token = self.storage.create_pending_turn(
                room_id=room.id,
                seat_id=seat.id,
                round_number=round_number,
                snapshot_message_id=snapshot_id,
                remaining_rounds=remaining_rounds,
                ttl_seconds=self.turn_ttl_seconds,
            )
            issued.append((seat, turn, token))
        room = self._write_room(room.id, status="waiting_for_agent")
        if self.grokbot_dispatcher is None:
            return room
        if not self.public_url:
            raise ValueError("SYMPOSIA_PUBLIC_URL is required to wake Grok Bot seats")
        for seat, turn, token in issued:
            target = grokbot_target_for(seat, self.registry)
            payload = build_wake_payload(
                room=room,
                seat=seat,
                turn=turn,
                reply_token=token,
                public_url=self.public_url,
                messages=messages,
            )
            try:
                await self.grokbot_dispatcher.wake(payload, target)
            except Exception as exc:
                self.storage.fail_pending_turn(
                    room_id=room.id,
                    seat_id=seat.id,
                    turn_id=turn.turn_id,
                    token_hash=turn.token_hash,
                )
                raise GrokBotDispatchError(str(exc)) from exc
        return room

    def _remaining_rounds_from_turns(self, room: Room) -> int:
        turns = self.storage.list_pending_turns(room.id, status=None)
        if not turns:
            return 0
        latest_round = room.rounds_completed + 1 if room.rule in ROUND_RULES else None
        relevant = [
            turn
            for turn in turns
            if turn.round_number == latest_round or (latest_round is None and turn.round_number is None)
        ]
        if not relevant:
            relevant = turns
        return max(turn.remaining_rounds for turn in relevant)

    def _seat_spoke_in_round(self, room: Room, seat: Seat, round_number: int | None) -> bool:
        for message in self.storage.list_messages(room.id):
            if message.seat_id == seat.id and message.round_number == round_number:
                return True
        return False

    def _seat_spoke_after_snapshot(self, room: Room, seat: Seat) -> bool:
        turns = [
            turn
            for turn in self.storage.list_pending_turns(room.id, status=None)
            if turn.seat_id == seat.id
        ]
        snapshot = max((turn.snapshot_message_id for turn in turns), default=seat.last_seen_message_id)
        for message in self.storage.list_messages(room.id):
            if message.seat_id == seat.id and message.id > snapshot:
                return True
        return False

    async def _speak_sequential(self, room: Room, seat: Seat, round_number: int | None) -> Message:
        messages = self.storage.list_messages(room.id)
        snapshot_id = messages[-1].id if messages else 0
        request = self._request_for(room, seat, messages)
        result = await self._adapter_for(seat).execute(request)
        text = _result_text(seat, result)
        return self._commit_speech(room, seat, result, text, round_number, snapshot_id)

    async def _speak_parallel(
        self,
        room: Room,
        seats: list[Seat],
        round_number: int | None,
    ) -> list[Message]:
        messages = self.storage.list_messages(room.id)
        snapshot_id = messages[-1].id if messages else 0
        already = {
            seat.id
            for seat in seats
            if round_number is not None and self._seat_spoke_in_round(room, seat, round_number)
        }
        pending = [seat for seat in seats if seat.id not in already]
        prepared = [(seat, self._request_for(room, seat, messages)) for seat in pending]

        async def _run(seat: Seat, request: ExecutionRequest) -> tuple[Seat, ExecutionResult]:
            result = await self._adapter_for(seat).execute(request)
            return seat, result

        committed: dict[str, Message] = {}
        first_error: Exception | None = None
        tasks = [asyncio.create_task(_run(seat, request)) for seat, request in prepared]
        for finished in asyncio.as_completed(tasks):
            try:
                seat, result = await finished
                text = _result_text(seat, result)
                committed[seat.id] = self._commit_speech(
                    room, seat, result, text, round_number, snapshot_id
                )
            except Exception as exc:
                first_error = first_error or exc
        if first_error is not None:
            raise first_error
        return [committed[seat.id] for seat in pending if seat.id in committed]

    def _request_for(self, room: Room, seat: Seat, messages: list[Message]) -> ExecutionRequest:
        fresh = fresh_prompt(room, seat, messages)
        delta_messages = [
            message
            for message in messages
            if message.id > seat.last_seen_message_id and message.seat_id != seat.id
        ]
        prompt = delta_prompt(seat, delta_messages) if seat.session_id else fresh
        return ExecutionRequest(
            prompt=prompt,
            fresh_prompt=fresh,
            session_id=seat.session_id,
            model=seat.model,
            effort=seat.effort,
            network=seat.network,
            timeout_seconds=seat.timeout_seconds,
        )

    def _commit_speech(
        self,
        room: Room,
        seat: Seat,
        result: ExecutionResult,
        text: str,
        round_number: int | None,
        snapshot_id: int,
    ) -> Message:
        message = self.storage.add_message(
            room_id=room.id,
            seat_id=seat.id,
            sender=seat.name,
            role=seat.kind,
            content=text,
            round_number=round_number,
        )
        self.storage.update_seat_runtime(
            seat.id,
            session_id=result.session_id,
            last_seen_message_id=snapshot_id,
        )
        return message

    async def accept_callback_reply(
        self,
        *,
        room_id: str,
        seat_id: str,
        turn_id: str,
        token: str,
        content: str,
    ) -> dict[str, Any]:
        room_id = self._canonical_room_id(room_id)
        async with self._room_guard(room_id):
            room = self._require_room(room_id)
            if room.status == "closed":
                raise PendingTurnError("Room is closed")
            try:
                seat = self.storage.get_seat(seat_id)
            except KeyError:
                raise PendingTurnError("Pending turn does not match room and seat") from None
            if seat.room_id != room.id:
                raise PendingTurnError("Pending turn does not match room and seat")
            turn = self.storage.get_pending_turn(turn_id)
            round_number = turn.round_number if turn is not None else None
            snapshot_id = turn.snapshot_message_id if turn is not None else 0
            _pending, message = self.storage.commit_callback_reply(
                room_id=room.id,
                seat_id=seat.id,
                turn_id=turn_id,
                token=token,
                content=content,
                sender=seat.name,
                role=seat.kind,
                round_number=round_number,
                snapshot_message_id=snapshot_id,
            )
            latest = self.storage.get_room(room.id)
            return {
                "room_id": latest.id,
                "turn_id": turn_id,
                "message_id": message.id,
                "status": latest.status,
            }

    async def auto_advance_after_callback(self, room_id: str) -> dict[str, Any] | None:
        room_id = self._canonical_room_id(room_id)
        try:
            async with self._room_guard(room_id):
                room = self.storage.get_room(room_id)
                if room.status == "closed":
                    return None
                # A manual advance can settle the callback before this
                # background task acquires the lease. Do not start a new lap.
                if room.rule == "turn-based" and room.status != "waiting_for_agent":
                    return None
                return await self._advance_locked(room_id, None)
        except Exception as exc:
            async with self._room_guard(room_id):
                self._persist_advance_failure(room_id, exc)
            return None

    def _persist_advance_failure(self, room_id: str, error: Exception) -> Room:
        detail = str(error).strip() or error.__class__.__name__
        try:
            room = self.storage.get_room(room_id)
        except KeyError:
            raise
        if room.status == "closed":
            return room
        self.storage.add_message(
            room_id=room.id,
            seat_id=None,
            sender="system",
            role="system",
            content=detail,
            round_number=room.rounds_completed if room.rule in ROUND_RULES else None,
        )
        return self._write_room(
            room.id,
            status="waiting_for_human",
            last_error=detail,
        )

    def _adapter_for(self, seat: Seat) -> BackendAdapter:
        if _is_grokbot(seat):
            raise ValueError("grokbot seats do not run through a local CLI adapter")
        if not seat.backend or seat.backend not in self.adapters:
            raise ValueError(f"No adapter registered for backend {seat.backend!r}")
        return self.adapters[seat.backend]

    def _advance_payload(self, room: Room, produced: list[Message]) -> dict[str, Any]:
        return {
            "room_id": room.id,
            "messages": [message_to_dict(message) for message in produced],
            "status": room.status,
            "next_speaker": self._next_speaker(room),
            "pending_speakers": [speaker_brief(seat) for seat in self._pending_seats(room)],
            "rounds_completed": room.rounds_completed,
        }

    def _room_view(self, room: Room) -> dict[str, Any]:
        return {
            "room_id": room.id,
            "status": room.status,
            "roster": [seat_to_dict(seat) for seat in self.storage.list_seats(room.id)],
            "next_speaker": self._next_speaker(room),
            "pending_speakers": [speaker_brief(seat) for seat in self._pending_seats(room)],
        }

    def _next_speaker(self, room: Room) -> dict[str, Any] | None:
        if room.status == "closed":
            return None
        pending = self._pending_seats(room)
        if room.status == "waiting_for_agent":
            return speaker_brief(pending[0]) if pending else None
        seats = self.storage.list_seats(room.id)
        if not seats:
            return None
        if room.rule == "turn-based":
            return speaker_brief(seats[room.next_seat_index % len(seats)])
        if room.status == "waiting_for_human":
            for seat in seats:
                if not is_invokable(seat):
                    return speaker_brief(seat)
        invokable = [seat for seat in seats if is_invokable(seat)]
        if len(invokable) == 1:
            return speaker_brief(invokable[0])
        return None

    def _pending_seats(self, room: Room) -> list[Seat]:
        if room.status == "closed":
            return []
        seats = self.storage.list_seats(room.id)
        if not seats:
            return []
        pending_turns = self.storage.list_pending_turns(room.id)
        if pending_turns:
            wanted = {turn.seat_id for turn in pending_turns}
            return [seat for seat in seats if seat.id in wanted]
        if (
            room.rule != "turn-based"
            and room.max_rounds is not None
            and room.rounds_completed >= room.max_rounds
        ):
            return []
        if room.rule == "turn-based":
            count = len(seats)
            start = room.next_seat_index % count
            pending: list[Seat] = []
            for step in range(room.round_cursor or count):
                seat = seats[(start + step) % count]
                if not is_invokable(seat):
                    break
                pending.append(seat)
            return pending
        invokable = [seat for seat in seats if is_invokable(seat)]
        if room.rule == "rounds" and room.rounds_mode == "sequential" and room.round_cursor > 0:
            start = room.round_cursor
            if start >= len(invokable):
                return []
            return invokable[start:]
        return invokable


def _seat_row(draft: SeatDraft, position: int) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "position": position,
        "name": draft.name,
        "kind": draft.kind,
        "agent_name": draft.agent_name,
        "backend": draft.backend,
        "model": draft.model,
        "effort": draft.effort,
        "network": draft.network,
        "instructions": draft.instructions,
        "timeout_seconds": draft.timeout_seconds,
    }


def _result_text(seat: Seat, result: ExecutionResult) -> str:
    text = result.text.strip()
    if not text:
        raise BackendError(f"{seat.name} returned an empty response")
    if not result.session_id:
        raise BackendError(f"{seat.name} did not return a session id")
    return text


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is required")
    return value.strip()


def _optional_positive(value: int | None, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _non_negative(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _is_grokbot(seat: Seat) -> bool:
    return seat.backend == GROKBOT_BACKEND
