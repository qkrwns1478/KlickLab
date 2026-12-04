"""MCP 장기 토큰(klk_) 인증 테스트. DB 없이 가짜 저장소와 주입한 시계로 확인한다."""

# ruff: noqa: F811  (client·executor 픽스처를 test_mcp_server 에서 가져와 쓴다)
import asyncio
from datetime import UTC, datetime

import pytest

from app.auth import InvalidToken
from app.main import app
from app.mcp.limits import McpLimiter
from app.mcp.runtime import CallRecorder, McpRuntime
from app.mcp.tokens import TokenRow, TokenVerifier, hash_token
from tests.conftest import FakeMcpStore
from tests.test_mcp_server import (  # noqa: F401
    _auth,
    call,
    client,
    executor,
    rpc,
)

T0 = 1_800_000_000.0  # 테스트 시계의 시작 (epoch 초)
TOKEN = "klk_" + "A" * 43


class Clock:
    def __init__(self, now: float = T0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def row(token_id=1, *, expires_in=3600.0, revoked=False, scope="mcp:read", sdk_key="key-1"):
    return TokenRow(
        token_id=token_id,
        user_id="u1",
        email="a@b.c",
        sdk_key=sdk_key,
        scope=scope,
        expires_at=datetime.fromtimestamp(T0 + expires_in, UTC),
        revoked_at=datetime.fromtimestamp(T0, UTC) if revoked else None,
    )


def add(store: FakeMcpStore, token: str = TOKEN, **kwargs) -> TokenRow:
    r = row(**kwargs)
    store.tokens[hash_token(token)] = r
    return r


def verifier(store, clock, **kwargs) -> TokenVerifier:
    return TokenVerifier(store, clock=clock, **kwargs)


# --- TokenVerifier -----------------------------------------------------------


async def test_valid_token_passes(mcp_store):
    add(mcp_store)
    v = await verifier(mcp_store, Clock()).verify(TOKEN)
    assert (v.token_id, v.user_id, v.email, v.sdk_key) == (1, "u1", "a@b.c", "key-1")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"revoked": True},
        {"expires_in": -1},
        {"scope": "mcp:write"},
    ],
)
async def test_rejects_revoked_expired_or_wrong_scope(mcp_store, kwargs):
    add(mcp_store, **kwargs)
    with pytest.raises(InvalidToken):
        await verifier(mcp_store, Clock()).verify(TOKEN)


async def test_rejects_unknown_token_and_stores_only_hash(mcp_store):
    with pytest.raises(InvalidToken):
        await verifier(mcp_store, Clock()).verify(TOKEN)
    assert mcp_store.lookups == [hash_token(TOKEN)]
    assert TOKEN not in mcp_store.lookups[0]


async def test_revoked_token_passes_until_cache_expires(mcp_store):
    clock = Clock()
    v = verifier(mcp_store, clock, cache_seconds=60)
    add(mcp_store)
    await v.verify(TOKEN)

    add(mcp_store, revoked=True)  # 백엔드에서 폐기
    clock.advance(59)
    await v.verify(TOKEN)  # 캐시 만료 전: 아직 통과
    assert len(mcp_store.lookups) == 1

    clock.advance(2)  # 캐시 만료
    with pytest.raises(InvalidToken):
        await v.verify(TOKEN)
    assert len(mcp_store.lookups) == 2


async def test_expiry_is_checked_against_clock_even_when_cached(mcp_store):
    clock = Clock()
    v = verifier(mcp_store, clock, cache_seconds=3600)
    add(mcp_store, expires_in=30)
    await v.verify(TOKEN)
    clock.advance(31)
    with pytest.raises(InvalidToken):
        await v.verify(TOKEN)
    assert len(mcp_store.lookups) == 1


async def test_unknown_token_is_cached_only_briefly(mcp_store):
    clock = Clock()
    v = verifier(mcp_store, clock, negative_cache_seconds=5)
    for _ in range(3):
        with pytest.raises(InvalidToken):
            await v.verify(TOKEN)
    assert len(mcp_store.lookups) == 1

    add(mcp_store)  # 그 사이에 발급된 토큰
    clock.advance(6)
    await v.verify(TOKEN)


async def test_store_failure_rejects_without_caching(mcp_store):
    clock = Clock()
    v = verifier(mcp_store, clock)

    def boom(_):
        raise RuntimeError("db down")

    mcp_store.find_by_hash = boom
    with pytest.raises(InvalidToken):
        await v.verify(TOKEN)

    del mcp_store.find_by_hash  # 복구되면 바로 다시 조회한다
    add(mcp_store)
    await v.verify(TOKEN)


async def test_last_used_is_touched_at_most_once_a_minute(mcp_store):
    clock = Clock()
    v = verifier(mcp_store, clock, touch_interval_seconds=60)
    add(mcp_store)
    for _ in range(5):
        await v.verify(TOKEN)
    await v.drain()
    assert mcp_store.touched == [1]

    clock.advance(30)
    await v.verify(TOKEN)
    await v.drain()
    assert mcp_store.touched == [1]

    clock.advance(31)
    await v.verify(TOKEN)
    await v.drain()
    assert mcp_store.touched == [1, 1]


async def test_touch_failure_does_not_block_request(mcp_store):
    add(mcp_store)
    mcp_store.fail_touch = True
    v = verifier(mcp_store, Clock())
    assert (await v.verify(TOKEN)).token_id == 1
    await v.drain()  # 예외가 새어 나오지 않는다


async def test_lookup_runs_off_the_event_loop(mcp_store):
    import threading

    seen = []
    add(mcp_store)
    original = mcp_store.find_by_hash
    mcp_store.find_by_hash = lambda h: (seen.append(threading.current_thread()), original(h))[1]
    await verifier(mcp_store, Clock()).verify(TOKEN)
    assert seen and seen[0] is not threading.main_thread()
    await asyncio.sleep(0)


# --- /mcp 엔드포인트 ---------------------------------------------------------


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def runtime(client, mcp_store, clock):
    """lifespan 이 시작된 뒤 주입한 시계로 검증기를 바꾼다."""
    rt = McpRuntime(
        store=mcp_store,
        verifier=TokenVerifier(mcp_store, clock=clock, cache_seconds=60),
        recorder=CallRecorder(mcp_store),
        limiter=McpLimiter(),
    )
    app.state.mcp_runtime = rt
    return rt


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_long_lived_token_authenticates_mcp(client, runtime, mcp_store):
    add(mcp_store)
    r = rpc(client, "tools/list", headers=bearer(TOKEN))
    assert r.status_code == 200
    assert len(r.json()["result"]["tools"]) == 10


def test_unknown_revoked_expired_tokens_get_401(client, runtime, mcp_store):
    assert rpc(client, "tools/list", headers=bearer(TOKEN)).status_code == 401
    add(mcp_store, "klk_" + "B" * 43, revoked=True)
    add(mcp_store, "klk_" + "C" * 43, expires_in=-5)
    for t in ("klk_" + "B" * 43, "klk_" + "C" * 43):
        r = rpc(client, "tools/list", headers=bearer(t))
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == "Bearer"


def test_revoked_token_rejected_after_cache_expiry(client, runtime, mcp_store, clock):
    add(mcp_store)
    assert rpc(client, "tools/list", headers=bearer(TOKEN)).status_code == 200
    add(mcp_store, revoked=True)
    clock.advance(30)
    assert rpc(client, "tools/list", headers=bearer(TOKEN)).status_code == 200  # 캐시 안
    clock.advance(31)
    assert rpc(client, "tools/list", headers=bearer(TOKEN)).status_code == 401


def test_jwt_path_still_works_without_touching_token_store(client, runtime, mcp_store):
    assert rpc(client, "tools/list", headers=_auth()).status_code == 200
    assert mcp_store.lookups == []


def test_rest_api_accepts_only_jwt(client, runtime, mcp_store):
    add(mcp_store)
    assert client.get("/agent/me", headers=bearer(TOKEN)).status_code == 401
    assert client.get("/agent/me", headers=_auth()).status_code == 200
    assert mcp_store.lookups == []
