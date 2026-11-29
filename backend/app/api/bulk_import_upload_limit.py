"""Pure ASGI request-body size guard for bulk-import upload endpoints.

Bounds direct backend requests (including chunked, missing, or forged Content-Length)
before Starlette's multipart parser can spool an oversized payload to disk, while
preserving FastAPI/RFC 9457 application/problem+json 413 responses.
"""

from __future__ import annotations

import re

from fastapi.responses import JSONResponse
from starlette.formparsers import MultiPartException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.application.bulk_import.limits import MAX_BULK_IMPORT_REQUEST_BODY_BYTES


class _RequestBodyTooLarge(MultiPartException):
    """Internal control-flow signal raised by the bounded receive wrapper.

    Subclasses Starlette's MultiPartException so every supported Starlette version
    (including 0.38.x permitted by fastapi>=0.115.0) explicitly closes and unlinks
    any spooled multipart temporary files in MultiPartParser.parse().
    """

    def __init__(self) -> None:
        super().__init__("Upload request body too large.")


def _problem_response(*, status_code: int, title: str, detail: str, path: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "type": "about:blank",
            "title": title,
            "status": status_code,
            "detail": detail,
            "instance": path,
            "request_id": None,
        },
        media_type="application/problem+json",
    )


def _parse_content_length(headers: list[tuple[bytes, bytes]]) -> tuple[int | None, bool]:
    """Return (length, valid). Rejects malformed, negative, or conflicting headers."""
    values: list[int] = []
    for raw_name, raw_value in headers:
        if raw_name.lower() != b"content-length":
            continue
        try:
            text = raw_value.decode("ascii").strip()
            if not text or not text.isascii() or not text.isdigit():
                return None, False
            values.append(int(text))
        except (UnicodeDecodeError, ValueError):
            return None, False
    if not values:
        return None, True
    if len(set(values)) > 1:
        return None, False
    return values[0], True


class BulkImportUploadLimitMiddleware:
    """Enforce a hard byte limit on POST /<api_prefix>/(racks|equipment|catalog)/import-jobs."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        api_prefix: str = "/api/v1",
        max_body_bytes: int = MAX_BULK_IMPORT_REQUEST_BODY_BYTES,
    ) -> None:
        self.app = app
        prefix = api_prefix.rstrip("/")
        self._path_re = re.compile(rf"^{re.escape(prefix)}/(racks|equipment|catalog)/import-jobs/?$")
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not self._path_re.match(path):
            await self.app(scope, receive, send)
            return

        content_length, valid = _parse_content_length(scope.get("headers") or [])
        if not valid:
            resp = _problem_response(
                status_code=400,
                title="Bad Request",
                detail="Malformed or conflicting Content-Length header.",
                path=path,
            )
            await resp(scope, receive, send)
            return

        if content_length is not None and content_length > self.max_body_bytes:
            resp = _problem_response(
                status_code=413,
                title="Payload Too Large",
                detail=f"Upload request body exceeds the maximum allowed size of {self.max_body_bytes} bytes.",
                path=path,
            )
            await resp(scope, receive, send)
            return

        received_bytes = 0
        limit_exceeded = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received_bytes, limit_exceeded
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body") or b""
                received_bytes += len(body)
                if received_bytes > self.max_body_bytes:
                    limit_exceeded = True
                    raise _RequestBodyTooLarge()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            # FastAPI's request.form() catches ordinary exceptions raised during multipart
            # parsing and converts them into a 400 response. When our receive wrapper tripped
            # the size limit, suppress that downstream 400 so the middleware emits 413 instead
            # while still letting Starlette's MultiPartParser finally-block close/unlink any
            # partial SpooledTemporaryFile cleanly.
            if limit_exceeded:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _RequestBodyTooLarge:
            limit_exceeded = True

        if limit_exceeded and not response_started:
            resp = _problem_response(
                status_code=413,
                title="Payload Too Large",
                detail=f"Upload request body exceeds the maximum allowed size of {self.max_body_bytes} bytes.",
                path=path,
            )
            await resp(scope, receive, send)
