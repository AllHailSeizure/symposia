"""CLI backends for text-only Symposia turns."""

from symposia.adapters.base import BackendAdapter, BackendError, ExecutionRequest, ExecutionResult
from symposia.adapters.codex import CodexAdapter
from symposia.adapters.cursor import CursorAdapter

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
