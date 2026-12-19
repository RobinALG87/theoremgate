"""Bound inbound payloads, attach correlation IDs, log requests, and apply HTTP security headers."""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time

from starlette.responses import JSONResponse, PlainTextResponse

logger = logging.getLogger(__name__)

_NO_STORE_PREFIXES = ("/v1/", "/mcp", "/connectors/")
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Logged when the client went away before any response started (nginx convention).
CLIENT_CLOSED_REQUEST = 499


def _log_safe(value: str) -> str:
    """Escape backslashes and non-printable characters so one request logs as one line."""
    out = []
    for char in value:
        if char == "\\":
            out.append("\\\\")
        elif char.isprintable():
            out.append(char)
        else:
            code = ord(char)
            out.append(
                {"\n": "\\n", "\r": "\\r", "\t": "\\t"}.get(char)
                or (f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}")
            )
    return "".join(out)


class RequestMetrics:
    """Thread-safe in-process HTTP counters exposed to admin Prometheus scraping."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests_total = 0
        self.errors_total = 0

    def record(self, status_code: int) -> None:
        with self._lock:
            self.requests_total += 1
            if status_code >= 500:
                self.errors_total += 1

    def snapshot(self) -> tuple[int, int]:
        with self._lock:
            return self.requests_total, self.errors_total


def _resolve_request_id(headers: list[tuple[bytes, bytes]]) -> str:
    for name, value in headers:
        if name.lower() == b"x-request-id":
            try:
                candidate = value.decode("ascii").strip()
            except UnicodeDecodeError:
                break
            if _SAFE_REQUEST_ID.fullmatch(candidate):
                return candidate
            break
    return secrets.token_hex(12)


class RequestLimit:
    def __init__(self, app, limit=65536, metrics: RequestMetrics | None = None):
        self.app = app
        self.limit = limit
        self.metrics = metrics or RequestMetrics()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        started = time.monotonic()
        path = scope.get("path", "")
        method = scope.get("method", "")
        raw_headers = scope.get("headers", [])
        request_id = _resolve_request_id(raw_headers)
        no_store = any(path.startswith(prefix) for prefix in _NO_STORE_PREFIXES)
        status_holder = [CLIENT_CLOSED_REQUEST]
        started_response = [False]

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                started_response[0] = True
                status_holder[0] = int(message.get("status", 500))
                headers = list(message.get("headers", []))
                names = {name.lower() for name, _ in headers}
                if b"x-request-id" not in names:
                    headers.append((b"x-request-id", request_id.encode("ascii")))
                if b"x-content-type-options" not in names:
                    headers.append((b"x-content-type-options", b"nosniff"))
                if b"referrer-policy" not in names:
                    headers.append((b"referrer-policy", b"no-referrer"))
                if no_store and b"cache-control" not in names:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        try:
            if method not in {"POST", "PUT", "PATCH"}:
                return await self.app(scope, receive, send_with_headers)

            for name, value in raw_headers:
                if name.lower() == b"content-length":
                    try:
                        if int(value) > self.limit:
                            return await JSONResponse(
                                {"detail": "request_too_large"}, status_code=413
                            )(scope, receive, send_with_headers)
                    except ValueError:
                        pass
                    break

            parts, size = [], 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body = message.get("body", b"")
                size += len(body)
                if size > self.limit:
                    return await JSONResponse({"detail": "request_too_large"}, status_code=413)(
                        scope, receive, send_with_headers
                    )
                parts.append(body)
                if not message.get("more_body", False):
                    break
            pending = True

            async def replay():
                nonlocal pending
                if pending:
                    pending = False
                    return {
                        "type": "http.request",
                        "body": b"".join(parts),
                        "more_body": False,
                    }
                return await receive()

            await self.app(scope, replay, send_with_headers)
        except Exception:
            # Starlette's outer ServerErrorMiddleware would answer with the raw ``send`` and
            # drop correlation and security headers; answer here, then re-raise for logging.
            if not started_response[0]:
                status_holder[0] = 500
                await PlainTextResponse("Internal Server Error", status_code=500)(
                    scope, receive, send_with_headers
                )
            raise
        finally:
            self.metrics.record(status_holder[0])
            duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            logger.info(
                "http_request method=%s path=%s status=%d duration_ms=%.2f request_id=%s",
                _log_safe(method),
                _log_safe(path),
                status_holder[0],
                duration_ms,
                request_id,
            )
