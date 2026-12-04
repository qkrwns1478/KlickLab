"""모든 MCP tool 을 감싸는 공통 래퍼: 호출 제한, 호출 기록(DB), Prometheus 지표, 트레이스.

관측 코드의 실패가 tool 응답을 바꾸지 않도록 기록 단계의 예외는 로그만 남긴다.
"""

import asyncio
import functools
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import Any
from uuid import uuid4

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app import metrics, tracing
from app.api.runs import shared_tracer
from app.config import Settings
from app.mcp.auth import McpUser, current_mcp_user
from app.mcp.limits import RateLimited
from app.mcp.runtime import get_runtime
from app.mcp.store import CallRecord

log = logging.getLogger(__name__)

MAX_INPUT_CHARS = 20_000
MAX_ERROR_CHARS = 1000

SUCCEEDED, TOOL_ERROR, FAILED, REJECTED = "succeeded", "tool_error", "failed", "rejected"


def result_data(result: Any) -> dict[str, Any] | None:
    """tool 반환값에서 구조화 데이터를 꺼낸다 (dict 또는 CallToolResult)."""
    if isinstance(result, dict):
        return result
    data = getattr(result, "structured_content", None)
    return data if isinstance(data, dict) else None


def row_count_of(result: Any) -> int | None:
    """알 수 있을 때만 행 수를 돌려준다: run_sql 은 rowCount, 그 밖에는 가장 긴 목록의 길이."""
    data = result_data(result)
    if data is None:
        return None
    count = data.get("rowCount")
    if isinstance(count, int) and not isinstance(count, bool):
        return count
    lengths = [len(v) for v in data.values() if isinstance(v, list)]
    return max(lengths) if lengths else None


def _inputs(
    fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> dict[str, Any]:
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs).arguments
    except TypeError:
        bound = dict(kwargs)
    clipped = tracing.clip(bound, MAX_INPUT_CHARS)
    return clipped if isinstance(clipped, dict) else {"value": clipped}


def _observe(
    app: Any,
    settings: Settings,
    user: McpUser,
    tool: str,
    inputs: dict[str, Any],
    result: Any,
    status: str,
    error: str | None,
    started_at: Any,
    seconds: float,
) -> None:
    rows = row_count_of(result)
    duration_ms = round(seconds * 1000)
    metrics.record_mcp_tool(tool, status, seconds)
    runtime = get_runtime(app, settings)
    runtime.recorder.record(
        CallRecord(
            user_id=user.user_id,
            sdk_key=user.sdk_key,
            token_id=user.token_id,
            tool=tool,
            input=inputs,
            status=status,
            error=error,
            row_count=rows,
            duration_ms=duration_ms,
        )
    )
    tracer = shared_tracer(app.state, settings)
    if not tracer.enabled:
        return
    data = result_data(result) or {}
    sql = data.get("sql") if tool == "run_sql" else None
    sql = sql or inputs.get("sql")
    trace = tracer.start(
        run_id=str(uuid4()),
        name=f"mcp.{tool}",
        question=json.dumps(inputs, ensure_ascii=False, default=str)[:2000],
        user_id=user.user_id,
        tags=["mcp", tool],
        metadata={"tool": tool, "tokenId": user.token_id},
    )
    meta = {"tool": tool, "userId": user.user_id, "rowCount": rows, "durationMs": duration_ms}
    if sql:
        meta["sql"] = sql
    output = {"status": status, "rowCount": rows}
    trace.span(
        tool,
        input=inputs,
        output=output,
        start=started_at,
        end=tracing.now(),
        metadata=meta,
        error=error,
    )
    trace.end(output=output, status=status, metadata={"durationMs": duration_ms})


def wrap_tool(
    fn: Callable[..., Awaitable[Any]],
    tool: str,
    app: Any,
    settings_provider: Callable[[], Settings],
) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        user = current_mcp_user()
        settings = settings_provider()
        inputs = _inputs(fn, args, kwargs)
        started, started_at = time.perf_counter(), tracing.now()
        status, error, result = SUCCEEDED, None, None
        try:
            limiter = get_runtime(app, settings).limiter
            limiter.check_rate(user.user_id, settings.mcp_rate_limit_per_minute)
            slot = (
                limiter.sql_slot(user.user_id, settings.mcp_run_sql_concurrency)
                if tool == "run_sql"
                else nullcontext()
            )
            with slot:
                result = await fn(*args, **kwargs)
            return result
        except RateLimited as e:
            status, error = REJECTED, str(e)
            raise ToolError(error) from None
        except ToolError as e:
            status, error = TOOL_ERROR, str(e)
            raise
        except (Exception, asyncio.CancelledError) as e:
            status, error = FAILED, f"{type(e).__name__}: {e}"[:MAX_ERROR_CHARS]
            raise
        finally:
            try:
                _observe(
                    app,
                    settings,
                    user,
                    tool,
                    inputs,
                    result,
                    status,
                    error[:MAX_ERROR_CHARS] if error else None,
                    started_at,
                    time.perf_counter() - started,
                )
            except Exception:
                log.warning("MCP 호출 관측 실패 (tool=%s)", tool, exc_info=True)

    return wrapper


def instrument_tools(
    mcp: MCPServer[Any], app: Any, settings_provider: Callable[[], Settings]
) -> None:
    """이후 mcp.add_tool 로 등록하는 모든 tool 에 wrap_tool 을 적용한다."""
    add_tool = mcp.add_tool

    def add_instrumented(fn: Callable[..., Any], name: str | None = None, **kwargs: Any) -> None:
        tool = name or fn.__name__
        add_tool(wrap_tool(fn, tool, app, settings_provider), name=tool, **kwargs)

    mcp.add_tool = add_instrumented  # type: ignore[method-assign]
