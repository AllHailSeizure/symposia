"""Grok Bot webhook wake payloads and HTTP dispatch."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Protocol
from urllib.parse import urljoin

import httpx2

from symposia.agents import AgentDefinition, AgentRegistry
from symposia.models import GROKBOT_BACKEND, Message, PendingTurn, Room, Seat, message_to_dict
from symposia.prompts import format_message

CONTEXT_CHAR_CAP = 24_000
CALLBACK_PATH_PREFIX = "/callbacks/grokbot"


class GrokBotDispatchError(RuntimeError):
    """A Grok Bot webhook could not be delivered."""


class GrokBotDispatcher(Protocol):
    async def wake(self, payload: dict[str, Any], target: AgentDefinition) -> None:
        """Deliver one wake payload to the configured Grok Bot webhook."""


def callback_url(public_url: str, room_id: str, seat_id: str, turn_id: str) -> str:
    base = public_url.rstrip("/") + "/"
    path = f"{CALLBACK_PATH_PREFIX.lstrip('/')}/{room_id}/{seat_id}/{turn_id}"
    return urljoin(base, path)


def grokbot_target_for(seat: Seat, registry: AgentRegistry) -> AgentDefinition:
    if seat.backend != GROKBOT_BACKEND:
        raise ValueError(f"Seat {seat.name} is not a Grok Bot seat")
    if not seat.agent_name:
        raise ValueError(
            f"Grok Bot seat {seat.name} must be loaded from user-level agent configuration"
        )
    agents = registry.load()
    agent = agents.get(seat.agent_name)
    if agent is None or agent.backend != GROKBOT_BACKEND:
        raise ValueError(
            f"Grok Bot seat {seat.name} has no user-level webhook configuration"
        )
    if agent.source != "global":
        raise ValueError(
            f"Grok Bot webhook configuration for {seat.name} must come from user-level agents"
        )
    if not agent.webhook_url:
        raise ValueError(f"Grok Bot agent {agent.name} is missing a webhook_url")
    return agent


def build_wake_payload(
    *,
    room: Room,
    seat: Seat,
    turn: PendingTurn,
    reply_token: str,
    public_url: str,
    messages: list[Message],
) -> dict[str, Any]:
    delta_messages = [
        message
        for message in messages
        if message.id > seat.last_seen_message_id and message.seat_id != seat.id
    ]
    recent = _bounded_context(messages)
    return {
        "room_id": room.id,
        "turn_id": turn.turn_id,
        "seat_id": seat.id,
        "callback_url": callback_url(public_url, room.id, seat.id, turn.turn_id),
        "reply_token": reply_token,
        "topic": room.topic,
        "instructions": seat.instructions
        or "Contribute a concise, useful perspective on the topic.",
        "delta": [message_to_dict(message) for message in delta_messages],
        "recent_context": recent,
    }


def sign_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class HttpGrokBotDispatcher:
    """POST wake payloads to the user-configured Grok Bot webhook."""

    def __init__(self, timeout_seconds: float = 15.0) -> None:
        self.timeout_seconds = timeout_seconds

    async def wake(self, payload: dict[str, Any], target: AgentDefinition) -> None:
        if not target.webhook_url:
            raise GrokBotDispatchError(f"Grok Bot agent {target.name} is missing a webhook_url")
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", **target.webhook_header_map()}
        if target.webhook_secret:
            headers["X-Symposia-Signature"] = sign_payload(target.webhook_secret, body)
        try:
            async with httpx2.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(target.webhook_url, content=body, headers=headers)
        except httpx2.HTTPError as exc:
            raise GrokBotDispatchError(f"Grok Bot webhook request failed: {exc}") from exc
        if response.status_code >= 400:
            raise GrokBotDispatchError(
                f"Grok Bot webhook returned HTTP {response.status_code}"
            )


def _bounded_context(messages: list[Message]) -> list[dict[str, Any]] | str:
    if not messages:
        return "(no messages yet)"
    rendered = "\n".join(format_message(message) for message in messages)
    if len(rendered) <= CONTEXT_CHAR_CAP:
        return [message_to_dict(message) for message in messages]
    kept: list[Message] = []
    size = 0
    for message in reversed(messages):
        line = format_message(message)
        extra = len(line) + (1 if kept else 0)
        if kept and size + extra > CONTEXT_CHAR_CAP:
            break
        kept.append(message)
        size += extra
    kept.reverse()
    return [message_to_dict(message) for message in kept]
