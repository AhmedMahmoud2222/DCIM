"""Unit, ASGI middleware, and Nginx regression tests for Wave 1 Package 1 (B-2 & B-4)."""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import FastAPI, File, UploadFile
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from app.api.bulk_import_upload_limit import BulkImportUploadLimitMiddleware
from app.application.bulk_import.limits import MAX_BULK_IMPORT_FILE_SIZE_BYTES, MAX_BULK_IMPORT_REQUEST_BODY_BYTES
from app.application.bulk_import.resolvers import (
    INT4_MAX,
    INT4_MIN,
    RowRejected,
    optional_decimal_bounded,
    optional_float,
    optional_int,
    optional_ip_address,
    optional_str_bounded,
    preview_value,
    require_str_bounded,
)
from app.application.bulk_import.upload import read_validated_upload
from app.core.errors import ApiError


class _RecordingUploadFile:
    """Minimal UploadFile stand-in that records the exact `size` passed to `.read(size)`."""

    def __init__(self, payload: bytes) -> None:
        self._buf = BytesIO(payload)
        self.read_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return self._buf.read(size)


def _make_limited_app(*, api_prefix: str = "/api/v1", max_body_bytes: int = 1024) -> FastAPI:
    mini = FastAPI()
    mini.add_middleware(BulkImportUploadLimitMiddleware, api_prefix=api_prefix, max_body_bytes=max_body_bytes)

    @mini.post(f"{api_prefix.rstrip('/')}/racks/import-jobs")
    async def _upload(file: UploadFile = File(...)):
        data = await file.read()
        return JSONResponse({"size": len(data)}, status_code=202)

    @mini.post(f"{api_prefix.rstrip('/')}/other")
    async def _other(file: UploadFile = File(...)):
        data = await file.read()
        return JSONResponse({"size": len(data)}, status_code=200)

    return mini


async def _run_raw_asgi(
    asgi_app,
    *,
    path: str,
    headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
) -> tuple[int, dict[str, str], bytes, int]:
    """Drive an ASGI app directly with arbitrary headers and body chunks (no client-side framing)."""
    idx = 0
    chunks_consumed = 0

    async def receive():
        nonlocal idx, chunks_consumed
        if idx < len(chunks):
            chunk = chunks[idx]
            idx += 1
            chunks_consumed += 1
            return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    status_code = 0
    resp_headers: dict[str, str] = {}
    body_parts: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            resp_headers.update({k.decode("latin1").lower(): v.decode("latin1") for k, v in message.get("headers", [])})
        elif message["type"] == "http.response.body":
            body_parts.append(message.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    await asgi_app(scope, receive, send)
    return status_code, resp_headers, b"".join(body_parts), chunks_consumed


def _multipart_payload(file_bytes: bytes, boundary: str = "----dcimtest") -> tuple[bytes, bytes]:
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="test.xlsx"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("ascii") + file_bytes + f"\r\n--{boundary}--\r\n".encode("ascii")
    ct = f"multipart/form-data; boundary={boundary}".encode("ascii")
    return ct, body


@pytest.mark.asyncio
async def test_read_validated_upload_uses_bounded_read():
    oversized = b"PK\x03\x04" + b"a" * (MAX_BULK_IMPORT_FILE_SIZE_BYTES + 100)
    fake = _RecordingUploadFile(oversized)
    with pytest.raises(ApiError) as exc_info:
        await read_validated_upload(fake)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 413
    assert fake.read_sizes == [MAX_BULK_IMPORT_FILE_SIZE_BYTES + 1]


@pytest.mark.asyncio
async def test_asgi_middleware_rejects_oversized_content_length_before_reading():
    mini = _make_limited_app(max_body_bytes=512)
    ct, body = _multipart_payload(b"PK\x03\x04" + b"x" * 1024)
    status, headers, raw, consumed = await _run_raw_asgi(
        mini,
        path="/api/v1/racks/import-jobs",
        headers=[(b"content-type", ct), (b"content-length", str(len(body)).encode("ascii"))],
        chunks=[body],
    )
    assert status == 413
    assert headers["content-type"].startswith("application/problem+json")
    assert consumed == 0
    assert b"Payload Too Large" in raw


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_headers",
    [
        [(b"content-length", b"-1")],
        [(b"content-length", b"not-a-number")],
        [(b"content-length", b"100"), (b"content-length", b"200")],
    ],
)
async def test_asgi_middleware_rejects_malformed_or_conflicting_content_length(bad_headers):
    mini = _make_limited_app(max_body_bytes=512)
    status, headers, _raw, consumed = await _run_raw_asgi(
        mini,
        path="/api/v1/equipment/import-jobs",
        headers=bad_headers,
        chunks=[b"hello"],
    )
    assert status == 400
    assert headers["content-type"].startswith("application/problem+json")
    assert consumed == 0


@pytest.mark.asyncio
async def test_asgi_middleware_returns_413_for_chunked_or_missing_content_length():
    mini = _make_limited_app(max_body_bytes=512)
    ct, body = _multipart_payload(b"PK\x03\x04" + b"x" * 2048)
    chunks = [body[i : i + 200] for i in range(0, len(body), 200)]
    status, headers, raw, consumed = await _run_raw_asgi(
        mini,
        path="/api/v1/racks/import-jobs",
        headers=[(b"content-type", ct), (b"transfer-encoding", b"chunked")],
        chunks=chunks,
    )
    assert status == 413
    assert headers["content-type"].startswith("application/problem+json")
    assert b"Payload Too Large" in raw
    # Stopped as soon as cumulative chunks crossed 512 bytes (3 * 200 = 600), not all 11 chunks.
    assert consumed <= 4


@pytest.mark.asyncio
async def test_asgi_middleware_returns_413_for_forged_small_content_length():
    mini = _make_limited_app(max_body_bytes=512)
    ct, body = _multipart_payload(b"PK\x03\x04" + b"x" * 1024)
    chunks = [body[i : i + 256] for i in range(0, len(body), 256)]
    status, headers, _raw, consumed = await _run_raw_asgi(
        mini,
        path="/api/v1/racks/import-jobs",
        headers=[(b"content-type", ct), (b"content-length", b"100")],
        chunks=chunks,
    )
    assert status == 413
    assert headers["content-type"].startswith("application/problem+json")
    assert consumed <= 3


@pytest.mark.asyncio
async def test_asgi_middleware_closes_rolled_spooled_tempfiles_on_streamed_413(monkeypatch):
    import tempfile

    import starlette.formparsers as fp

    tracked: list[tempfile.SpooledTemporaryFile] = []
    real_spooled = tempfile.SpooledTemporaryFile

    def _tracking_spooled(*args, **kwargs):
        kwargs["max_size"] = 64  # force rollover to disk well below the 512-byte limit
        f = real_spooled(*args, **kwargs)
        tracked.append(f)
        return f

    monkeypatch.setattr(fp, "SpooledTemporaryFile", _tracking_spooled)

    mini = _make_limited_app(max_body_bytes=512)
    ct, body = _multipart_payload(b"PK\x03\x04" + b"x" * 2048)
    chunks = [body[i : i + 200] for i in range(0, len(body), 200)]
    status, headers, _raw, _consumed = await _run_raw_asgi(
        mini,
        path="/api/v1/racks/import-jobs",
        headers=[(b"content-type", ct), (b"transfer-encoding", b"chunked")],
        chunks=chunks,
    )
    assert status == 413
    assert headers["content-type"].startswith("application/problem+json")
    assert tracked, "expected multipart parser to create and roll a SpooledTemporaryFile"
    assert any(f._rolled for f in tracked), "expected SpooledTemporaryFile to roll to disk before 413"
    assert all(f.closed for f in tracked), "all rolled SpooledTemporaryFiles must be explicitly closed after 413"


@pytest.mark.asyncio
async def test_asgi_middleware_honors_custom_api_prefix_and_allows_small_or_other_routes():
    mini = _make_limited_app(api_prefix="/custom/v2", max_body_bytes=512)
    transport = ASGITransport(app=mini)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ok = await client.post("/custom/v2/racks/import-jobs", files={"file": ("ok.xlsx", b"PK\x03\x04tiny")})
        assert ok.status_code == 202
        too_big = await client.post("/custom/v2/racks/import-jobs", files={"file": ("big.xlsx", b"PK\x03\x04" + b"x" * 600)})
        assert too_big.status_code == 413
        unrelated = await client.post("/custom/v2/other", files={"file": ("big.bin", b"x" * 600)})
        assert unrelated.status_code == 200


def test_resolvers_numeric_inet_and_length_bounds():
    assert optional_int(42, "n") == 42
    assert optional_int(42.0, "n") == 42
    assert optional_int("42.0", "n") == 42
    assert optional_int(INT4_MIN, "n") == INT4_MIN
    assert optional_int(INT4_MAX, "n") == INT4_MAX
    for bad_int in (True, False, 3.7, "3.7", float("inf"), float("-inf"), float("nan"), "inf", "1e9999", INT4_MAX + 1, INT4_MIN - 1):
        with pytest.raises(RowRejected):
            optional_int(bad_int, "n")

    for bad_float in (True, False, float("inf"), float("nan"), "nan", "inf", "1" * 65):
        with pytest.raises(RowRejected):
            optional_float(bad_float, "f")

    assert optional_decimal_bounded("9999999.999", "width_value", precision=10, scale=3) == 9999999.999
    with pytest.raises(RowRejected):
        # Rounds to 10000000.000 in PostgreSQL Numeric(10, 3) -> overflow.
        optional_decimal_bounded("9999999.9999", "width_value", precision=10, scale=3)
    assert optional_decimal_bounded("99999999.99", "rated_power_w", precision=10, scale=2, non_negative=True) == 99999999.99
    with pytest.raises(RowRejected):
        optional_decimal_bounded("99999999.999", "rated_power_w", precision=10, scale=2, non_negative=True)
    with pytest.raises(RowRejected):
        optional_decimal_bounded("-0.01", "rated_power_w", precision=10, scale=2, non_negative=True)

    assert optional_ip_address("10.0.0.1") == "10.0.0.1"
    assert optional_ip_address("2001:db8::1") == "2001:db8::1"
    for bad_ip in ("not-an-ip", "10.0.0.1/24", "fe80::1%eth0", "999.999.999.999"):
        with pytest.raises(RowRejected):
            optional_ip_address(bad_ip)

    assert require_str_bounded("abc", "tag", max_length=3) == "abc"
    with pytest.raises(RowRejected):
        require_str_bounded("abcd", "tag", max_length=3)
    assert optional_str_bounded("abc", "notes", max_length=3) == "abc"
    with pytest.raises(RowRejected):
        optional_str_bounded("abcd", "notes", max_length=3)
    assert len(preview_value("x" * 500, limit=80)) == 80


def test_nginx_conf_sets_endpoint_specific_bulk_import_limit_without_widening_api():
    repo_root = Path(__file__).resolve().parents[3]
    conf = (repo_root / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    bulk_block = re.search(
        r"location\s+~\s+\^/api/v1/\(racks\|equipment\|catalog\)/import-jobs\$\s*\{([^}]*)\}",
        conf,
        re.S,
    )
    assert bulk_block is not None, "missing endpoint-specific bulk-import Nginx location block"
    body = bulk_block.group(1)
    assert "client_max_body_size 11m;" in body
    assert "proxy_pass http://backend:8000;" in body
    for header in ("Host $host", "X-Real-IP $remote_addr", "X-Forwarded-For $proxy_add_x_forwarded_for", "X-Forwarded-Proto $scheme"):
        assert f"proxy_set_header {header};" in body

    api_block = re.search(r"location\s+/api/\s*\{([^}]*)\}", conf, re.S)
    assert api_block is not None
    assert "client_max_body_size" not in api_block.group(1)
    assert MAX_BULK_IMPORT_REQUEST_BODY_BYTES == 11 * 1024 * 1024
