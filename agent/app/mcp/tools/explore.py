"""탐색 tool: 지식 검색, 테이블 구조, 읽기 전용 SQL.

sdk_key 는 인자로 받지 않고 인증 미들웨어가 넣은 사용자에서만 꺼낸다.
"""

import asyncio
from collections.abc import Callable
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from app.agent.tools.describe_table import DescribeTable
from app.agent.tools.run_sql import RunSQL, _round
from app.agent.tools.search_knowledge import SearchKnowledge
from app.api.ask import shared_executor
from app.config import Settings
from app.knowledge.context import get_shared_retriever
from app.mcp.adapters import call_handler
from app.mcp.auth import current_mcp_user
from app.sql.executor import SQLExecutor

# 지정하지 않은 힌트는 클라이언트가 스펙 기본값(destructive·openWorld = true)으로 보여 준다
_READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)

_SQL_RULES = (
    "사용 규칙: 지표 계산식은 먼저 search_knowledge 로 확인한다. "
    "컬럼은 describe_table 로 확인한 뒤 쓴다. "
    "events 는 WHERE 에 timestamp 기간 조건이 필수이고, 가능하면 agg_* 집계 테이블을 쓴다. "
    "sdk_key 조건은 DB 가 자동으로 거르므로 쓰지 않는다. 날짜·시간은 Asia/Seoul 기준이다."
)


class ExploreTools:
    def __init__(self, app: Any, settings_provider: Callable[[], Settings]):
        self._app = app
        self._settings = settings_provider
        self._executor: SQLExecutor | None = None
        self._describe: DescribeTable | None = None
        self._run_sql: RunSQL | None = None

    async def _handlers(self) -> tuple[DescribeTable, RunSQL, Settings]:
        settings = self._settings()
        # 풀 생성이 DB 에 닿을 수 있어 이벤트 루프 밖에서 만든다
        executor = await asyncio.to_thread(shared_executor, self._app.state, settings)
        if executor is not self._executor:  # describe_table 의 컬럼 캐시는 executor 단위다
            self._executor = executor
            self._describe = DescribeTable(executor)
            self._run_sql = RunSQL(executor, max_rows=settings.sql_max_rows)
        assert self._describe is not None and self._run_sql is not None
        return self._describe, self._run_sql, settings

    async def search_knowledge(
        self, query: str, kind: Literal["table", "metric", "example", "glossary"] | None = None
    ) -> dict[str, Any]:
        user = current_mcp_user()
        settings = self._settings()
        retriever = await asyncio.to_thread(get_shared_retriever, settings)
        handler = SearchKnowledge(retriever, k=settings.knowledge_search_k)
        args = {"query": query, "kind": kind}
        outcome = await call_handler(handler, args, user.sdk_key)
        return {"documents": outcome.for_model["documents"]}

    async def describe_table(self, table: str) -> dict[str, Any]:
        user = current_mcp_user()
        describe, _, _ = await self._handlers()
        outcome = await call_handler(describe, {"table_name": table}, user.sdk_key)
        assert outcome.output is not None
        return {k: v for k, v in outcome.output.items() if k != "ok"}

    async def run_sql(self, sql: str) -> dict[str, Any]:
        user = current_mcp_user()
        _, run_sql, settings = await self._handlers()
        outcome = await call_handler(run_sql, {"sql": sql}, user.sdk_key)
        out = outcome.output or {}
        limit = settings.mcp_tool_result_rows
        row_count = out["rowCount"]
        rows = [[_round(v) for v in row] for row in out["rows"][:limit]]
        result: dict[str, Any] = {
            "columns": out["columns"],
            "rows": rows,
            "rowCount": row_count,
            "truncated": out["truncated"] or len(rows) < row_count,
            "limitApplied": out["limitApplied"],
            "elapsedMs": out["elapsedMs"],
            "sql": out["sql"],
        }
        if len(rows) < row_count:
            result["note"] = (
                f"{row_count}행 중 앞 {len(rows)}행만 보여 준다. "
                "필요하면 집계하거나 ORDER BY / LIMIT 으로 좁혀 다시 조회하라."
            )
        return result


def register_explore_tools(
    mcp: MCPServer[Any], app: Any, settings_provider: Callable[[], Settings]
) -> ExploreTools:
    tools = ExploreTools(app, settings_provider)
    mcp.add_tool(
        tools.search_knowledge,
        name="search_knowledge",
        description=(
            "지식 베이스에서 테이블 설명, 지표 정의·계산식, 용어·기간 표현, 예시 SQL 을 검색한다. "
            "지표를 계산하기 전에 먼저 호출해 계산식을 확인한다. "
            "query 는 찾을 내용(예: 재방문율 계산), kind 는 문서 종류를 좁힐 때만 쓴다."
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.describe_table,
        name="describe_table",
        description=(
            "조회 가능한 테이블의 컬럼, 타입, 설명과 최근 샘플 3행을 돌려준다. "
            "SQL 을 쓰기 전에 컬럼 이름을 확인하는 데 쓴다. events 는 timestamp 기간 조건이 "
            "필수이므로 가능하면 agg_* 집계 테이블을 먼저 살펴본다."
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.run_sql,
        name="run_sql",
        description=(
            "읽기 전용 PostgreSQL SELECT(또는 WITH ... SELECT) 한 문장을 실행한다. "
            "거절되거나 실패하면 사유를 오류로 돌려준다. " + _SQL_RULES
        ),
        annotations=_READ_ONLY,
    )
    return tools
