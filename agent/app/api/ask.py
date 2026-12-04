import logging
import threading
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.agent.text_to_sql import AskResult, Status, TextToSQL
from app.auth import AuthUser, current_user
from app.config import Settings, get_settings
from app.knowledge.context import get_knowledge_context
from app.llm import LLMClient, LLMError, build_llm_client
from app.sql.executor import SQLExecutor, build_executor

log = logging.getLogger(__name__)
router = APIRouter(prefix="/agent")
_build_lock = threading.Lock()


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class AskRequest(_Camel):
    question: str = Field(min_length=1, max_length=500)


class TableResult(_Camel):
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool


class UsageOut(_Camel):
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int


class AskResponse(_Camel):
    status: Status
    question: str
    sql: str | None
    answer: str | None
    error: str | None
    result: TableResult | None
    usage: UsageOut
    timings: dict[str, int]

    @classmethod
    def of(cls, r: AskResult) -> "AskResponse":
        table = None
        if r.result is not None:
            table = TableResult(
                columns=r.result.columns,
                rows=r.result.rows,
                row_count=r.result.row_count,
                truncated=r.result.truncated,
            )
        return cls(
            status=r.status,
            question=r.question,
            sql=r.sql,
            answer=r.answer,
            error=r.error,
            result=table,
            usage=UsageOut(**vars(r.usage)),
            timings=r.timings,
        )


def build_sql_executor(settings: Settings) -> SQLExecutor:
    return build_executor(
        settings.dsn(read_only=True),
        token_dsn=settings.dsn(read_only=False),
        statement_timeout_ms=settings.sql_statement_timeout_ms,
        result_rows=settings.sql_result_rows,
        max_plan_cost=settings.sql_max_plan_cost,
    )


def get_shared_llm(request: Request, settings: Settings = Depends(get_settings)) -> LLMClient:
    """/agent/ask 와 /agent/runs 가 한 클라이언트를 쓴다 (요청 간격·폴백 쿨다운·커넥션 풀 공유)."""
    state = request.app.state
    with _build_lock:
        if getattr(state, "llm", None) is None:
            try:
                state.llm = build_llm_client(settings)
            except LLMError as e:
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from None
    return state.llm


def shared_executor(state: Any, settings: Settings) -> SQLExecutor:
    """app.state 의 공유 Executor 를 지연 생성한다 (REST·MCP 가 같은 커넥션 풀을 쓴다)."""
    with _build_lock:
        if getattr(state, "executor", None) is None:
            state.executor = build_sql_executor(settings)
    return state.executor


def get_shared_executor(
    request: Request, settings: Settings = Depends(get_settings)
) -> SQLExecutor:
    return shared_executor(request.app.state, settings)


def build_text_to_sql(
    settings: Settings, llm: LLMClient | None = None, executor: SQLExecutor | None = None
) -> TextToSQL:
    return TextToSQL(
        llm or build_llm_client(settings),
        executor or build_sql_executor(settings),
        sql_params={
            "max_tokens": settings.llm_sql_max_tokens,
            "reasoning_effort": settings.llm_sql_reasoning_effort,
        },
        answer_params={
            "max_tokens": settings.llm_answer_max_tokens,
            "reasoning_effort": settings.llm_answer_reasoning_effort,
        },
        max_rows=settings.sql_max_rows,
        knowledge=get_knowledge_context(settings),
    )


def get_text_to_sql(
    request: Request,
    settings: Settings = Depends(get_settings),
    llm: LLMClient = Depends(get_shared_llm),
    executor: SQLExecutor = Depends(get_shared_executor),
) -> TextToSQL:
    state = request.app.state
    with _build_lock:  # 동기 의존성이라 스레드풀에서 실행된다
        if getattr(state, "text_to_sql", None) is None:
            try:
                state.text_to_sql = build_text_to_sql(settings, llm, executor)
            except LLMError as e:
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from None
    return state.text_to_sql


@router.post("/ask", response_model=AskResponse, response_model_by_alias=True)
async def ask(
    body: AskRequest,
    user: AuthUser = Depends(current_user),
    pipeline: TextToSQL = Depends(get_text_to_sql),
) -> AskResponse:
    """질문 하나에 대해 SQL 을 1회 생성·검증·실행하고 결과로 답한다 (Phase 1, 비스트리밍)."""
    try:
        result = await pipeline.ask(body.question.strip(), user.sdk_key)
    except LLMError as e:
        log.warning("LLM 호출 실패: %s", str(e)[:500])
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, e.user_message) from None
    return AskResponse.of(result)
