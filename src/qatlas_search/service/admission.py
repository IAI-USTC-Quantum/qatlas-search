"""Immediate process-local admission, before body reading and sync dispatch.

All /v1/search requests share the search cap: choosing scorer-only after JSON
parsing would leave the decoder/threadpool admission boundary unprotected.
No waiting tasks, executor queue or per-query cache is created by this limiter.
Each ASGI app/worker has its own independent counters; multiply by workers.
"""
from __future__ import annotations

from threading import BoundedSemaphore

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class AdmissionMiddleware:
    def __init__(self, app: ASGIApp, generation_limit: int, search_limit: int,
                 service_token: str | None = None):
        self.app = app
        self.service_token = service_token
        self.slots = {"/v1/scoring/generate": BoundedSemaphore(generation_limit),
                      "/v1/search": BoundedSemaphore(search_limit)}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        root = scope.get("root_path", "").rstrip("/")
        if root and (path == root or path.startswith(root + "/")):
            path = path[len(root):]
        path = path.rstrip("/")
        slots = self.slots.get(path)
        if scope["type"] != "http" or scope.get("method") != "POST" or slots is None:
            await self.app(scope, receive, send)
            return
        generation = path == "/v1/scoring/generate"
        if self.service_token:
            authorization = next((value.decode("latin-1") for key, value in scope.get("headers", [])
                                  if key.lower() == b"authorization"), None)
            if authorization != f"Bearer {self.service_token}":
                body = {"detail": "invalid or missing bearer token"}
                if generation:
                    body = {"detail": {"code": "unauthorized", "message": "invalid or missing bearer token"},
                            "usage": {"llm_tokens": 0}}
                await JSONResponse(body, status_code=401)(scope, receive, send)
                return
        if not slots.acquire(blocking=False):
            body = {"detail": {"code": "rate_limited", "message": "Process request concurrency limit reached."}}
            if generation:
                body["usage"] = {"llm_tokens": 0}
            await JSONResponse(body, status_code=429, headers={"Retry-After": "1"})(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            slots.release()
