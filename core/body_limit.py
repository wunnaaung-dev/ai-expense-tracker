"""Request body size limit, enforced before Starlette buffers or spools the body.

Pure ASGI so it sees the raw `http.request` messages: a declared Content-Length
over the limit is refused before anything is read, and a body without one
(chunked) is counted as it streams and cut off once it passes the limit. Either
way the client gets 413 `{"code": "request_too_large", "max_bytes": N}`.

The per-upload checks in the routers stay as the second line: this only bounds
the whole request.
"""
import json
from typing import Dict, Optional

from starlette.types import ASGIApp, Message, Receive, Scope, Send

MB = 1024 * 1024
# A 5 MB sheet plus the multipart framing and the mapping field.
IMPORT_PREVIEW_MAX_BYTES = 6 * MB
# Up to 10 slip photos of 2 MB each (or one 10 MB voice clip), plus framing.
EXTRACT_MAX_BYTES = 25 * MB
DEFAULT_MAX_BYTES = 1 * MB

PATH_LIMITS: Dict[str, int] = {
    "/api/v1/import/preview": IMPORT_PREVIEW_MAX_BYTES,
    "/api/v1/entries/extract": EXTRACT_MAX_BYTES,
}


class _TooLarge(Exception):
    pass


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, default: int = DEFAULT_MAX_BYTES,
                 limits: Optional[Dict[str, int]] = None):
        self.app = app
        self.default = default
        self.limits = PATH_LIMITS if limits is None else limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.limits.get(scope["path"].rstrip("/") or "/", self.default)

        declared = _content_length(scope)
        if declared is not None and declared > limit:
            await _reject(send, limit)
            return

        received = 0
        exceeded = False
        started = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _TooLarge()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            # Whatever the app makes of the aborted read (a 400 from the form
            # parser, a 500 from the error middleware) is replaced by the 413.
            if exceeded:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded and not started:
            await _reject(send, limit)


def _content_length(scope: Scope) -> Optional[int]:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _reject(send: Send, limit: int) -> None:
    body = json.dumps({"code": "request_too_large", "max_bytes": limit}).encode()
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
        ],
    })
    await send({"type": "http.response.body", "body": body})
