"""Shared room, seat, and message records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

RULES = ("turn-based", "rounds", "open-brainstorm", "second-opinion")
ROUNDS_MODES = ("sequential", "parallel")
STATUSES = ("active", "waiting_for_human", "waiting_for_agent", "closed")
KINDS = ("human", "host", "agent")
ROLES = ("human", "host", "agent", "system")
BACKENDS = ("codex", "cursor")
GROKBOT_BACKEND = "grokbot"
USER_BACKENDS = (*BACKENDS, GROKBOT_BACKEND)
CLI_ONLY_FIELDS = ("model", "effort", "network")
GROKBOT_CONFIG_FIELDS = frozenset(
    {
        "webhook_url",
        "webhook",
        "callback_url",
        "auth",
        "authorization",
        "auth_header",
        "token",
        "secret",
        "api_key",
        "headers",
    }
)
PENDING_TURN_STATUSES = ("pending", "completed", "failed", "expired")

DEFAULT_NETWORK = False
DEFAULT_TIMEOUT_SECONDS = 300

ROUND_RULES = frozenset({"rounds", "open-brainstorm", "second-opinion"})


class HasKindAndBackend(Protocol):
    kind: str
    backend: str | None


def is_invokable(seat: HasKindAndBackend) -> bool:
    """Automated seats have a backend. Human seats always speak by posting."""

    return seat.kind != "human" and bool(seat.backend)


@dataclass(frozen=True, slots=True)
class Room:
    id: str
    topic: str
    rule: str
    status: str
    max_rounds: int | None
    rounds_completed: int
    rounds_mode: str
    next_seat_index: int
    # Sequential rounds: next automated-seat index. Turn-based: remaining lap seats (0 = idle).
    round_cursor: int
    temporary: bool
    created_at: str
    updated_at: str
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class Seat:
    id: str
    room_id: str
    position: int
    name: str
    kind: str
    agent_name: str | None
    backend: str | None
    model: str | None
    effort: str | None
    network: bool
    instructions: str | None
    timeout_seconds: int
    session_id: str | None
    last_seen_message_id: int


@dataclass(frozen=True, slots=True)
class Message:
    id: int
    room_id: str
    seat_id: str | None
    sender: str
    role: str
    content: str
    round_number: int | None
    created_at: str


@dataclass(frozen=True, slots=True)
class PendingTurn:
    turn_id: str
    room_id: str
    seat_id: str
    round_number: int | None
    snapshot_message_id: int
    token_hash: str
    status: str
    expires_at: str
    remaining_rounds: int
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class RoomLease:
    room_id: str
    owner_token: str
    expires_at: str
    acquired_at: str
    renewed_at: str


def room_to_dict(room: Room) -> dict[str, Any]:
    return {
        "id": room.id,
        "topic": room.topic,
        "rule": room.rule,
        "status": room.status,
        "max_rounds": room.max_rounds,
        "rounds_completed": room.rounds_completed,
        "rounds_mode": room.rounds_mode,
        "next_seat_index": room.next_seat_index,
        "round_cursor": room.round_cursor,
        "temporary": room.temporary,
        "created_at": room.created_at,
        "updated_at": room.updated_at,
        "last_error": room.last_error,
    }


def seat_to_dict(seat: Seat) -> dict[str, Any]:
    return {
        "id": seat.id,
        "room_id": seat.room_id,
        "position": seat.position,
        "name": seat.name,
        "kind": seat.kind,
        "agent_name": seat.agent_name,
        "backend": seat.backend,
        "model": seat.model,
        "effort": seat.effort,
        "network": seat.network,
        "instructions": seat.instructions,
        "timeout_seconds": seat.timeout_seconds,
        "session_id": seat.session_id,
        "last_seen_message_id": seat.last_seen_message_id,
    }


def message_to_dict(message: Message) -> dict[str, Any]:
    return {
        "id": message.id,
        "room_id": message.room_id,
        "seat_id": message.seat_id,
        "sender": message.sender,
        "role": message.role,
        "content": message.content,
        "round_number": message.round_number,
        "created_at": message.created_at,
    }


def speaker_brief(seat: Seat) -> dict[str, Any]:
    return {
        "id": seat.id,
        "name": seat.name,
        "kind": seat.kind,
        "position": seat.position,
        "backend": seat.backend,
    }
