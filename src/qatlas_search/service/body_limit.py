"""Bound search and survey bodies before JSON validation, including chunked input.

A Content-Length check alone does not bound streams. Buffer at most the limit
and replay a single message downstream; do not let an oversized body enter the
JSON decoder. This is a pure ASGI middleware, not BaseHTTPMiddleware, so no
request context/task or body-consumption surprises are introduced.
"""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from qatlas_search.scorers.schema import MAX_JSON_DEPTH, MAX_REQUEST_BYTES

# Keep both retrieval entry points under the same pre-parse safety envelope.
PROTECTED_SEARCH_PATHS = frozenset({"/v1/search", "/v1/survey-search", "/v1/scoring/generate"})


def _json_nesting_exceeded(body: bytearray) -> bool:
    """Structural depth only, not a second JSON parser; quoted brackets are data.

    Byte scanning is sufficient for JSON's ASCII delimiters and backslash/quote
    escapes. This avoids handing a tiny but deeply nested object to the recursive
    JSON decoder. Syntax errors remain the downstream decoder's responsibility.
    """
    depth = 0
    quoted = False
    escaped = False
    for byte in body:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:  # backslash
                escaped = True
            elif byte == 34:  # double quote
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):  # [ {
            depth += 1
            if depth > MAX_JSON_DEPTH:
                return True
        elif byte in (93, 125):  # ] }
            depth -= 1
    return False


class SearchBodyLimitMiddleware:
    def __init__(
        self, app: ASGIApp, max_bytes: int = MAX_REQUEST_BYTES,
        service_token: str | None = None,
    ):
        self.app = app
        self.max_bytes = max_bytes
        self.service_token = service_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # ASGI mounts/proxy root_path may be included in path or already removed.
        # Strip only a complete leading path segment, never an arbitrary prefix.
        path = scope.get("path", "")
        root = scope.get("root_path", "").rstrip("/")
        if root and (path == root or path.startswith(root + "/")):
            path = path[len(root):]
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or path.rstrip("/") not in PROTECTED_SEARCH_PATHS
        ):
            await self.app(scope, receive, send)
            return

        def response_factory(*, status_code, content):
            if path.rstrip("/") == "/v1/scoring/generate":
                if isinstance(content.get("detail"), str):
                    content["detail"] = {"code": "unauthorized", "message": content["detail"]}
                content["usage"] = {"llm_tokens": 0}
            return JSONResponse(status_code=status_code, content=content)

        # Authenticate search before reading/decoding its body. The route keeps
        # the same check as defense in depth; other endpoints are unchanged.
        if self.service_token:
            authorization = next((
                value.decode("latin-1") for key, value in scope.get("headers", [])
                if key.lower() == b"authorization"
            ), None)
            if authorization != f"Bearer {self.service_token}":
                response = response_factory(
                    status_code=401, content={"detail": "invalid or missing bearer token"},
                )
                await response(scope, receive, send)
                return

        async def too_large() -> None:
            response = response_factory(
                status_code=413,
                content={"detail": {
                    "code": "request_too_large",
                    "message": f"search request body exceeds {self.max_bytes} bytes",
                    "field": "body",
                }},
            )
            await response(scope, receive, send)

        # Fast rejection is optional; the measured byte count below remains
        # authoritative even when this header is missing or under-reports size.
        for key, value in scope.get("headers", []):
            if key.lower() == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    continue
                if declared > self.max_bytes:
                    await too_large()
                    return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.max_bytes:
                await too_large()
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        # Restrict the wire encoding to UTF-8 JSON. Python's decoder otherwise
        # auto-detects UTF-16/32 bytes, whose NUL-padded quote escapes would not
        # share the byte scanner's semantics. Escaped JSON \\u0000 is unaffected.
        try:
            body.decode("utf-8")
            if b"\x00" in body:
                raise UnicodeError
        except UnicodeError:
            response = response_factory(status_code=400, content={"detail": {
                "code": "request_encoding",
                "message": "search body must be UTF-8 JSON without literal NUL bytes",
                "field": "body",
            }})
            await response(scope, receive, send)
            return

        if _json_nesting_exceeded(body):
            response = response_factory(status_code=422, content={"detail": {
                "code": "request_nesting_limit",
                "message": f"JSON container nesting exceeds {MAX_JSON_DEPTH}",
                "field": "body",
            }})
            await response(scope, receive, send)
            return

        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, bounded_receive, send)
