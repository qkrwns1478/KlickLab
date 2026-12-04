"""MCP 용 DB 접근: 장기 토큰 조회·사용 시각 갱신과 tool 호출 기록. klicklab_agent 롤 연결을 쓴다.

권한은 마이그레이션(V9)이 정한다: mcp_tokens SELECT + last_used_at UPDATE, users(id, email, sdk_key)
SELECT, mcp_tool_calls INSERT. 읽기 전용 롤(사용자 SQL 실행)은 이 테이블에 접근할 수 없다.
"""

import json
from dataclasses import dataclass
from typing import Any

from psycopg_pool import ConnectionPool

from app.mcp.tokens import TokenRow


@dataclass(frozen=True)
class CallRecord:
    user_id: str
    sdk_key: str
    token_id: int | None
    tool: str
    input: dict[str, Any]
    status: str  # succeeded / tool_error / failed / rejected
    error: str | None
    row_count: int | None
    duration_ms: int


class PostgresMcpStore:
    def __init__(self, pool: ConnectionPool):
        self._pool = pool

    def find_by_hash(self, token_hash: str) -> TokenRow | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT t.id, t.user_id::text, u.email, u.sdk_key, t.scope, t.expires_at,"
                " t.revoked_at FROM mcp_tokens t JOIN users u ON u.id = t.user_id"
                " WHERE t.token_hash = %s",
                (token_hash,),
            ).fetchone()
        return None if row is None else TokenRow(*row)

    def touch(self, token_id: int) -> None:
        with self._pool.connection() as conn:
            conn.execute("UPDATE mcp_tokens SET last_used_at = now() WHERE id = %s", (token_id,))

    def insert_call(self, record: CallRecord) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO mcp_tool_calls (user_id, sdk_key, token_id, tool, input, status,"
                " error, row_count, duration_ms) VALUES (%s::uuid, %s, %s, %s, %s::jsonb, %s,"
                " %s, %s, %s)",
                (
                    record.user_id,
                    record.sdk_key,
                    record.token_id,
                    record.tool,
                    json.dumps(record.input, ensure_ascii=False, default=str),
                    record.status,
                    record.error,
                    record.row_count,
                    record.duration_ms,
                ),
            )

    def close(self) -> None:
        self._pool.close()


def build_mcp_store(dsn: str) -> PostgresMcpStore:
    pool = ConnectionPool(dsn, min_size=1, max_size=3, open=False, kwargs={"autocommit": True})
    pool.open(wait=False)
    return PostgresMcpStore(pool)
