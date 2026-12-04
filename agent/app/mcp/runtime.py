"""MCP 가 요청 사이에 공유하는 객체: DB 저장소, 토큰 검증기, 호출 제한, 호출 기록.

app.state.mcp_runtime 에 지연 생성하고 lifespan 이 끝날 때 닫는다. 테스트는 build_mcp_store 를
바꾸거나 app.state.mcp_runtime 에 직접 넣는다.
"""

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.config import Settings
from app.mcp.limits import McpLimiter
from app.mcp.store import CallRecord, build_mcp_store
from app.mcp.tokens import TokenStore, TokenVerifier

log = logging.getLogger(__name__)

_lock = threading.Lock()


class McpStore(TokenStore, Protocol):
    def insert_call(self, record: CallRecord) -> None: ...

    def close(self) -> None: ...


class CallRecorder:
    """tool 호출 기록을 백그라운드로 저장한다. 응답을 기다리게 하지 않고, 실패하면 로그만 남긴다."""

    def __init__(self, store: McpStore):
        self._store = store
        self._tasks: set[asyncio.Task[None]] = set()

    def record(self, record: CallRecord) -> None:
        task = asyncio.get_running_loop().create_task(self._write(record))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _write(self, record: CallRecord) -> None:
        try:
            await asyncio.to_thread(self._store.insert_call, record)
        except Exception:
            log.warning("MCP 호출 기록 저장 실패 (tool=%s)", record.tool, exc_info=True)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


@dataclass
class McpRuntime:
    store: McpStore
    verifier: TokenVerifier
    recorder: CallRecorder
    limiter: McpLimiter = field(default_factory=McpLimiter)

    async def aclose(self) -> None:
        await self.verifier.drain()
        await self.recorder.drain()
        await asyncio.to_thread(self.store.close)


def build_runtime(settings: Settings) -> McpRuntime:
    store = build_mcp_store(settings.dsn(read_only=False))
    return McpRuntime(
        store=store,
        verifier=TokenVerifier(
            store,
            cache_seconds=settings.mcp_token_cache_seconds,
            negative_cache_seconds=settings.mcp_token_negative_cache_seconds,
            touch_interval_seconds=settings.mcp_token_touch_interval_seconds,
        ),
        recorder=CallRecorder(store),
    )


def get_runtime(app: Any, settings: Settings) -> McpRuntime:
    with _lock:
        if getattr(app.state, "mcp_runtime", None) is None:
            app.state.mcp_runtime = build_runtime(settings)
    return app.state.mcp_runtime
