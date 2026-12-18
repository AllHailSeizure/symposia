"""Transport-agnostic contract for a text backend CLI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class BackendError(RuntimeError):
    """A backend CLI failed and, when this was a fresh start, will not be retried."""


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """One seat turn.

    ``prompt`` is what a resume call should see (delta messages only when a
    session already exists). ``fresh_prompt`` seeds a new session and is also
    the fallback when resume fails.
    """

    prompt: str
    fresh_prompt: str
    session_id: str | None
    model: str | None
    effort: str | None
    network: bool
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    session_id: str
    text: str
    fell_back: bool


class BackendAdapter(Protocol):
    name: str

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        """Run one turn, resuming ``session_id`` when it is set."""
