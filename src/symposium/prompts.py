"""Prompt text handed to backend CLIs.

Fresh sessions receive standing instructions, the room topic, and the full
transcript. Resumed sessions receive only messages the seat has not seen.
"""

from __future__ import annotations

from symposium.models import Message, Room, Seat


def format_message(message: Message) -> str:
    return f"{message.sender} ({message.role}): {message.content}"


def fresh_prompt(room: Room, seat: Seat, messages: list[Message]) -> str:
    instructions = seat.instructions or (
        "Contribute a concise, useful perspective on the topic."
    )
    if messages:
        transcript = "\n".join(format_message(message) for message in messages)
    else:
        transcript = "(no messages yet)"
    return (
        f"You are {seat.name} in a symposium.\n"
        f"Topic: {room.topic}\n"
        f"Rule: {room.rule}\n\n"
        f"Standing instructions:\n{instructions}\n\n"
        f"Full transcript so far:\n{transcript}\n\n"
        f"Respond as {seat.name}.\n"
        "Write only your own contribution."
    )


def delta_prompt(seat: Seat, messages: list[Message]) -> str:
    if messages:
        body = "\n".join(format_message(message) for message in messages)
    else:
        body = "(no new messages)"
    return f"New messages:\n{body}\n\nRespond as {seat.name}."
