"""F6: Argon2 hashing/verification must not run on the event loop. Each test replaces the
hasher with a deliberately slow synchronous function and runs a ticker coroutine alongside
the request. If the slow call ran on the loop, the ticker would stall for the full delay;
off-loaded to a worker thread, it keeps ticking. Each test fails against the pre-fix code."""

import asyncio
import time
import uuid

import pytest_asyncio
import redis.asyncio as aioredis

from app.application import auth_service, login_throttle
from app.core import security
from app.core.config import get_settings

PASSWORD = "correct horse battery staple"
SLOW_SECONDS = 0.5
TICK_SECONDS = 0.01
# Generous bound: well above normal scheduling jitter, well below SLOW_SECONDS.
MAX_ALLOWED_GAP = SLOW_SECONDS / 2


@pytest_asyncio.fixture(autouse=True)
async def _clean_throttle_keys():
    async def _wipe() -> None:
        client = aioredis.from_url(get_settings().redis_url)
        try:
            async for key in client.scan_iter(match=f"{login_throttle.KEY_PREFIX}*"):
                await client.delete(key)
        finally:
            await client.aclose()

    await _wipe()
    yield
    await _wipe()


def _slow(real, calls: list):
    def _wrapped(*args):
        calls.append(args)
        time.sleep(SLOW_SECONDS)
        return real(*args)

    return _wrapped


async def _max_loop_gap_during(request_coro):
    """Runs `request_coro` while a ticker measures the longest gap between its wake-ups."""
    done = asyncio.Event()
    gaps: list[float] = []

    async def _ticker() -> None:
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(TICK_SECONDS)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    ticker = asyncio.create_task(_ticker())
    try:
        response = await request_coro
    finally:
        done.set()
        await ticker
    return response, max(gaps, default=0.0)


async def test_login_known_user_does_not_block_event_loop(client, make_user, monkeypatch):
    await make_user("offload-known@example.com", PASSWORD, "Viewer")
    calls: list = []
    monkeypatch.setattr(auth_service, "verify_password", _slow(auth_service.verify_password, calls))

    resp, gap = await _max_loop_gap_during(
        client.post("/api/v1/auth/login", json={"email": "offload-known@example.com", "password": PASSWORD})
    )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    assert gap < MAX_ALLOWED_GAP, f"event loop stalled for {gap:.3f}s during login"


async def test_login_unknown_user_dummy_verify_runs_off_loop(client, monkeypatch):
    calls: list = []
    monkeypatch.setattr(auth_service, "verify_password", _slow(auth_service.verify_password, calls))

    resp, gap = await _max_loop_gap_during(
        client.post("/api/v1/auth/login", json={"email": "offload-nobody@example.com", "password": "whatever"})
    )
    assert resp.status_code == 401
    # Timing parity is preserved: the dummy hash is still verified exactly once.
    assert len(calls) == 1
    assert calls[0][1] == auth_service._DUMMY_PASSWORD_HASH
    assert gap < MAX_ALLOWED_GAP, f"event loop stalled for {gap:.3f}s during unknown-user login"


async def test_create_and_update_user_password_hash_off_loop(client, auth_headers, monkeypatch):
    admin = await auth_headers("Administrator")
    calls: list = []
    monkeypatch.setattr("app.api.v1.users.hash_password", _slow(security.hash_password, calls))

    email = f"offload-{uuid.uuid4().hex[:8]}@example.com"
    resp, gap = await _max_loop_gap_during(
        client.post("/api/v1/users", json={"email": email, "full_name": "Offload", "password": PASSWORD}, headers=admin)
    )
    assert resp.status_code == 201, resp.text
    assert gap < MAX_ALLOWED_GAP, f"event loop stalled for {gap:.3f}s during user create"
    user_id = resp.json()["id"]

    new_password = "another correct horse battery staple"
    resp, gap = await _max_loop_gap_during(
        client.patch(f"/api/v1/users/{user_id}", json={"password": new_password}, headers=admin)
    )
    assert resp.status_code == 200, resp.text
    assert gap < MAX_ALLOWED_GAP, f"event loop stalled for {gap:.3f}s during password change"
    assert len(calls) == 2

    # The off-loaded hash is the real one: the new password logs in.
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": new_password})
    assert login.status_code == 200, login.text
