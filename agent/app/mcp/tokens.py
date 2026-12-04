"""MCP 장기 토큰(klk_) 검증.

백엔드가 발급한 토큰은 해시(SHA-256)로만 mcp_tokens 에 저장되어 있다. 요청마다 해시로 조회하되
결과를 짧게 캐시하므로, 폐기·만료는 캐시 시간(기본 60초) 안에 반영된다.

* DB 호출은 스레드에서 실행해 이벤트 루프를 막지 않는다.
* last_used_at 은 토큰당 최대 touch_interval(기본 1분)에 한 번만, 백그라운드로 갱신한다. 실패해도
  요청을 막지 않는다.
* 시계는 주입할 수 있다 (테스트가 캐시 만료를 시간 흐름으로 확인한다).
"""

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.auth import InvalidToken

log = logging.getLogger(__name__)

TOKEN_PREFIX = "klk_"
SCOPE = "mcp:read"
MAX_CACHE_ENTRIES = 1024


@dataclass(frozen=True)
class TokenRow:
    """mcp_tokens 한 행과 users 의 현재 이메일·sdk_key (사용자가 없으면 조회되지 않는다)."""

    token_id: int
    user_id: str
    email: str
    sdk_key: str
    scope: str
    expires_at: datetime
    revoked_at: datetime | None


class TokenStore(Protocol):
    def find_by_hash(self, token_hash: str) -> TokenRow | None: ...

    def touch(self, token_id: int) -> None: ...


@dataclass(frozen=True)
class VerifiedToken:
    token_id: int
    user_id: str
    email: str
    sdk_key: str


def is_long_lived(token: str) -> bool:
    return token.startswith(TOKEN_PREFIX)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TokenVerifier:
    def __init__(
        self,
        store: TokenStore,
        *,
        cache_seconds: float = 60.0,
        negative_cache_seconds: float = 5.0,
        touch_interval_seconds: float = 60.0,
        clock: Callable[[], float] = time.time,
    ):
        self._store = store
        self._cache_seconds = cache_seconds
        self._negative_seconds = negative_cache_seconds
        self._touch_interval = touch_interval_seconds
        self._clock = clock  # 초 단위 epoch. 캐시 만료와 토큰 만료 판단에 같이 쓴다
        # 해시 -> (캐시 만료 시각, 조회 결과). 결과가 None 이면 없는 토큰
        self._cache: dict[str, tuple[float, TokenRow | None]] = {}
        self._last_touch: dict[int, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    async def verify(self, token: str) -> VerifiedToken:
        now = self._clock()
        token_hash = hash_token(token)
        row = await self._lookup(token_hash, now)
        if row is None or row.revoked_at is not None or row.scope != SCOPE:
            raise InvalidToken("유효하지 않은 토큰입니다.")
        if row.expires_at.timestamp() <= now:  # 만료는 캐시된 행으로도 바로 판단한다
            raise InvalidToken("만료된 토큰입니다.")
        self._touch(row.token_id, now)
        return VerifiedToken(row.token_id, row.user_id, row.email, row.sdk_key)

    async def _lookup(self, token_hash: str, now: float) -> TokenRow | None:
        cached = self._cache.get(token_hash)
        if cached is not None and cached[0] > now:
            return cached[1]
        try:
            row = await asyncio.to_thread(self._store.find_by_hash, token_hash)
        except Exception:
            # DB 장애는 통과시키지 않는다. 캐시도 하지 않아 복구되면 바로 다시 조회한다
            log.exception("MCP 토큰 조회 실패")
            raise InvalidToken("토큰을 확인할 수 없습니다. 잠시 후 다시 시도하세요.") from None
        ttl = self._cache_seconds if row is not None else self._negative_seconds
        self._remember(token_hash, now + ttl, row, now)
        return row

    def _remember(self, token_hash: str, until: float, row: TokenRow | None, now: float) -> None:
        if len(self._cache) >= MAX_CACHE_ENTRIES:  # 무작위 토큰으로 메모리를 채우지 못하게 한다
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            if len(self._cache) >= MAX_CACHE_ENTRIES:
                self._cache.clear()
        self._cache[token_hash] = (until, row)

    def _touch(self, token_id: int, now: float) -> None:
        last = self._last_touch.get(token_id)
        if last is not None and now - last < self._touch_interval:
            return
        self._last_touch[token_id] = now
        task = asyncio.get_running_loop().create_task(self._touch_now(token_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _touch_now(self, token_id: int) -> None:
        try:
            await asyncio.to_thread(self._store.touch, token_id)
        except Exception:
            log.warning("MCP 토큰 last_used_at 갱신 실패 (token_id=%s)", token_id, exc_info=True)

    async def drain(self) -> None:
        """진행 중인 백그라운드 갱신을 기다린다 (종료·테스트용)."""
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
