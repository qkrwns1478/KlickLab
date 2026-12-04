"""MCP 호출 제한: 사용자별 분당 호출 수와 run_sql 동시 실행 수.

프로세스 메모리 기반이다. agent 를 여러 인스턴스로 늘리면 한도가 인스턴스마다 따로 적용되어
사용자의 실제 한도는 (한도 × 인스턴스 수)가 된다. 정확히 맞추려면 Redis 같은 공유 저장소가 필요하다.
"""

import math
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager

WINDOW_SECONDS = 60.0


class RateLimited(Exception):
    """호출 제한 초과. 메시지는 클라이언트(LLM)에 그대로 보여 준다."""


class McpLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._calls: dict[str, deque[float]] = {}
        self._sql_running: defaultdict[str, int] = defaultdict(int)

    def check_rate(self, user_id: str, per_minute: int) -> None:
        """최근 60초의 호출이 한도 이상이면 거절한다. 거절된 호출은 횟수에 넣지 않는다."""
        if per_minute <= 0:  # 0 이하는 제한 없음
            return
        now = self._clock()
        calls = self._calls.setdefault(user_id, deque())
        while calls and now - calls[0] >= WINDOW_SECONDS:
            calls.popleft()
        if len(calls) >= per_minute:
            wait = max(1, math.ceil(WINDOW_SECONDS - (now - calls[0])))
            raise RateLimited(
                f"호출이 너무 많다: 분당 {per_minute}회까지 허용된다. "
                f"약 {wait}초 뒤에 다시 시도하라."
            )
        calls.append(now)
        if len(self._calls) > 1024:  # 오래 쉰 사용자의 빈 항목을 치운다
            for key in [
                k for k, v in self._calls.items() if not v or now - v[-1] >= WINDOW_SECONDS
            ]:
                del self._calls[key]

    @contextmanager
    def sql_slot(self, user_id: str, limit: int) -> Iterator[None]:
        """run_sql 동시 실행 자리를 잡는다. 가득 차 있으면 기다리지 않고 거절한다."""
        if limit <= 0:
            yield
            return
        if self._sql_running[user_id] >= limit:
            raise RateLimited(
                f"run_sql 을 동시에 {limit}개까지만 실행할 수 있다. "
                "진행 중인 조회가 끝난 뒤 다시 시도하라."
            )
        self._sql_running[user_id] += 1
        try:
            yield
        finally:
            self._sql_running[user_id] -= 1
            if self._sql_running[user_id] <= 0:
                del self._sql_running[user_id]
