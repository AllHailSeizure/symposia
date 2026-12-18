"""CLI backends for text-only symposium turns."""

from symposium.adapters.base import BackendAdapter, BackendError, ExecutionRequest, ExecutionResult
from symposium.adapters.codex import CodexAdapter
from symposium.adapters.cursor import CursorAdapter

__all__ = [
    "BackendAdapter",
    "BackendError",
    "CodexAdapter",
    "CursorAdapter",
    "ExecutionRequest",
    "ExecutionResult",
]


def default_adapters() -> dict[str, BackendAdapter]:
    return {
        "codex": CodexAdapter(),
        "cursor": CursorAdapter(),
    }
