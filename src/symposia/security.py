"""HTTP Funnel hardening: bearer auth, body caps, and rate limits."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections import defaultdict, deque
from typing import Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_REQUEST_BODY_BYTES = 1 * 1024 * 1024
DEFAULT_AUTH_RATE_LIMIT = 30
DEFAULT_CALLBACK_RATE_LIMIT = 60
DEFAULT_RATE_WINDOW_SECONDS = 60.0


def digest_equals(provided: str, expected: str) -> bool:
    """Compare secrets in constant time, including unequal lengths."""

    left = hashlib.sha256(provided.encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, remainder = authorization.partition(" ")
    if scheme.lower() != "bearer" or not remainder.strip():
        return None
    return remainder.strip()


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float = DEFAULT_RATE_WINDOW_SECONDS) -> None:
        if limit < 1:
            raise ValueError("rate limit must be a positive integer")
        self.limit = limit
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        bucket = self._hits[key]
        cutoff = current - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False
        bucket.append(current)
        return True


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {key.decode("latin1").lower(): value.decode("latin1") for key, value in scope.get("headers", [])}
        length = headers.get("content-length")
        if length is not None:
            try:
                if int(length) > self.max_bytes:
                    await _send_json(send, 413, {"error": "request body too large"})
                    return
            except ValueError:
                await _send_json(send, 400, {"error": "invalid content-length"})
                return

        received = 0
        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                await self.app(scope, receive, send)
                return
            chunk = message.get("body", b"")
            received += len(chunk)
            if received > self.max_bytes:
                await _send_json(send, 413, {"error": "request body too large"})
                return
            chunks.append(chunk)
            more = bool(message.get("more_body"))

        body = b"".join(chunks)
        consumed = False

        async def replay() -> Message:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class BearerAuthMiddleware:
    """Require a bearer token on MCP routes. Callback routes authenticate separately."""

    def __init__(
        self,
        app: ASGIApp,
        token: str,
        limiter: RateLimiter,
        *,
        exempt_prefixes: tuple[str, ...] = ("/callbacks/", "/health"),
    ) -> None:
        self.app = app
        self.token = token
        self.limiter = limiter
        self.exempt_prefixes = exempt_prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if any(path == prefix or path.startswith(prefix) for prefix in self.exempt_prefixes):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        provided = extract_bearer(request.headers.get("authorization"))
        client = _client_key(scope)
        if provided is None:
            if not self.limiter.allow(f"auth:{client}"):
                await _send_json(send, 429, {"error": "rate limit exceeded"})
                return
            await _send_json(send, 401, {"error": "missing bearer token"})
            return
        if not digest_equals(provided, self.token):
            if not self.limiter.allow(f"auth:{client}"):
                await _send_json(send, 429, {"error": "rate limit exceeded"})
                return
            await _send_json(send, 403, {"error": "invalid bearer token"})
            return
        await self.app(scope, receive, send)


def callback_rate_limited(limiter: RateLimiter, request: Request) -> Response | None:
    if limiter.allow(f"callback:{_client_key(request.scope)}"):
        return None
    return JSONResponse({"error": "rate limit exceeded"}, status_code=429)


def _client_key(scope: Scope) -> str:
    client = scope.get("client")
    if isinstance(client, (list, tuple)) and client:
        return str(client[0])
    return "unknown"


async def _send_json(send: Send, status: int, payload: dict[str, str]) -> None:
    body = JSONResponse(payload, status_code=status)
    await body({"type": "http"}, _empty_receive, send)


async def _empty_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


# Keep a typed alias so tests can assert the compare helper uses hmac.compare_digest.
CompareDigest = Callable[[bytes, bytes], bool]
