"""MCP 테스트 공통: DB 대신 메모리 저장소를 쓴다."""

from dataclasses import dataclass, field

import pytest

from app.mcp import runtime
from app.mcp.store import CallRecord
from app.mcp.tokens import TokenRow


@dataclass
class FakeMcpStore:
    """PostgresMcpStore 대역: 토큰 조회·사용 시각 갱신·호출 기록."""

    tokens: dict[str, TokenRow] = field(default_factory=dict)  # 해시 -> 행
    lookups: list[str] = field(default_factory=list)
    touched: list[int] = field(default_factory=list)
    calls: list[CallRecord] = field(default_factory=list)
    fail_touch: bool = False
    fail_insert: bool = False
    closed: bool = False

    def find_by_hash(self, token_hash):
        self.lookups.append(token_hash)
        return self.tokens.get(token_hash)

    def touch(self, token_id):
        if self.fail_touch:
            raise RuntimeError("db down")
        self.touched.append(token_id)

    def insert_call(self, record):
        if self.fail_insert:
            raise RuntimeError("db down")
        self.calls.append(record)

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def mcp_store(monkeypatch) -> FakeMcpStore:
    store = FakeMcpStore()
    monkeypatch.setattr(runtime, "build_mcp_store", lambda dsn: store)
    return store
