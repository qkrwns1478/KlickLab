"""MCP tool 공통 래퍼 테스트: 호출 기록, 호출 수 제한, 동시 실행 제한, 지표, 트레이스."""

# ruff: noqa: F811  (client·executor 픽스처를 test_mcp_server 에서 가져와 쓴다)
import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from prometheus_client import REGISTRY

from app.config import Settings, get_settings
from app.main import app
from app.mcp import auth
from app.mcp.instrument import row_count_of, wrap_tool
from app.mcp.limits import McpLimiter
from app.mcp.runtime import CallRecorder, McpRuntime
from app.mcp.tokens import TokenVerifier, hash_token
from app.sql.executor import QueryResult
from tests.test_mcp_server import (  # noqa: F401
    SECRET,
    FakeExecutor,
    _auth,
    call,
    executor,
    rpc,
)
from tests.test_mcp_tokens import TOKEN, add

SQL = "SELECT summary_date, visitors FROM agg_daily_users"
OVERVIEW = {"start_date": "2026-11-02", "end_date": "2026-12-04"}


def sample(tool: str, status: str) -> float:
    return (
        REGISTRY.get_sample_value("mcp_tool_calls_total", {"tool": tool, "status": status}) or 0.0
    )


def count(tool: str) -> float:
    return REGISTRY.get_sample_value("mcp_tool_duration_seconds_count", {"tool": tool}) or 0.0


def wait_for(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


@pytest.fixture
def client(executor):
    app.dependency_overrides[get_settings] = lambda: Settings(
        jwt_secret=SECRET,
        cors_allowed_origins="http://localhost:3000",
        mcp_rate_limit_per_minute=4,
        mcp_run_sql_concurrency=1,
    )
    with TestClient(app) as c:
        app.state.executor = executor
        yield c
        app.state.executor = None
    app.dependency_overrides.clear()


def recorded(store, n=1):
    assert wait_for(lambda: len(store.calls) >= n), "호출 기록이 저장되지 않았다"
    return store.calls


# --- 호출 기록 (end to end) --------------------------------------------------


def test_succeeded_call_is_recorded_with_user_input_and_rows(client, executor, mcp_store):
    executor.results.append(
        QueryResult(["d", "v"], [["2026-12-01", 3], ["2026-12-02", 4]], 2, False, 7)
    )
    before = sample("run_sql", "succeeded")
    call(client, "run_sql", {"sql": SQL}, headers=_auth(userId="u-1", sdk_key="tenant-A"))

    (rec,) = recorded(mcp_store)
    assert (rec.user_id, rec.sdk_key, rec.tool, rec.status) == (
        "u-1",
        "tenant-A",
        "run_sql",
        "succeeded",
    )
    assert rec.input == {"sql": SQL}
    assert rec.row_count == 2 and rec.error is None and rec.token_id is None
    assert rec.duration_ms >= 0
    assert sample("run_sql", "succeeded") == before + 1


def test_long_lived_token_call_records_token_id(client, executor, mcp_store):
    rt = McpRuntime(
        store=mcp_store,
        verifier=TokenVerifier(mcp_store),
        recorder=CallRecorder(mcp_store),
    )
    app.state.mcp_runtime = rt
    add(mcp_store, token_id=42)
    executor.results.append(QueryResult(["v"], [[1]], 1, False, 1))
    call(client, "run_sql", {"sql": SQL}, headers={"Authorization": f"Bearer {TOKEN}"})

    (rec,) = recorded(mcp_store)
    assert rec.token_id == 42 and rec.sdk_key == "key-1" and rec.user_id == "u1"
    assert hash_token(TOKEN) in mcp_store.lookups


def test_guard_violation_is_recorded_as_tool_error(client, mcp_store):
    before = sample("run_sql", "tool_error")
    result = call(client, "run_sql", {"sql": "DELETE FROM events"})
    assert result["isError"] is True

    (rec,) = recorded(mcp_store)
    assert rec.status == "tool_error" and rec.error
    assert sample("run_sql", "tool_error") == before + 1


def test_unexpected_exception_is_recorded_as_failed(client, executor, mcp_store):
    executor.results.append(RuntimeError("boom"))
    before = sample("get_overview", "failed")
    result = call(client, "get_overview", OVERVIEW)
    assert result["isError"] is True

    (rec,) = recorded(mcp_store)
    assert rec.status == "failed" and "boom" in rec.error
    assert rec.input == OVERVIEW
    assert sample("get_overview", "failed") == before + 1


def test_rate_limit_rejects_and_records_rejected(client, executor, mcp_store):
    for _ in range(4):  # 분당 4회
        executor.results.append(QueryResult(["v"], [[1]], 1, False, 1))
        assert not call(client, "run_sql", {"sql": SQL}).get("isError")
    before = sample("run_sql", "rejected")
    result = call(client, "run_sql", {"sql": SQL})

    assert result["isError"] is True
    assert (
        "분당 4회" in result["content"][0]["text"] and "다시 시도" in result["content"][0]["text"]
    )
    assert len(executor.executed) == 4  # 거절된 호출은 실행되지 않는다
    calls = recorded(mcp_store, 5)
    assert [c.status for c in calls].count("rejected") == 1
    assert sample("run_sql", "rejected") == before + 1
    # 다른 사용자는 영향이 없다
    executor.results.append(QueryResult(["v"], [[1]], 1, False, 1))
    assert not call(client, "run_sql", {"sql": SQL}, headers=_auth(userId="other")).get("isError")


def test_record_failure_does_not_break_the_call(client, executor, mcp_store):
    mcp_store.fail_insert = True
    executor.results.append(QueryResult(["v"], [[1]], 1, False, 1))
    assert not call(client, "run_sql", {"sql": SQL}).get("isError")


def test_every_tool_records_its_call(client, executor, mcp_store, monkeypatch):
    from app.knowledge.retriever import Hit

    class FakeRetriever:
        def search(self, query, *, kinds=None, k=5):
            return [Hit(kind="metric", name="m", title="t", content="c", score=1.0)]

    monkeypatch.setattr(
        "app.mcp.tools.explore.get_shared_retriever", lambda settings: FakeRetriever()
    )
    executor.results.append(QueryResult(["v"], [[1]], 1, False, 1))
    call(client, "run_sql", {"sql": SQL})
    call(client, "describe_table", {"table": "users"})
    call(client, "search_knowledge", {"query": "재방문율"})
    by_tool = {c.tool: c for c in recorded(mcp_store, 3)}
    assert set(by_tool) == {"run_sql", "describe_table", "search_knowledge"}
    assert by_tool["describe_table"].status == "tool_error"
    assert by_tool["search_knowledge"].row_count == 1
    assert by_tool["search_knowledge"].input == {"query": "재방문율", "kind": None}


# --- 래퍼 단위 (동시 실행 제한, 트레이스) ------------------------------------


class FakeTrace:
    def __init__(self):
        self.spans, self.ended = [], []

    def span(self, name, **kwargs):
        self.spans.append((name, kwargs))

    def end(self, **kwargs):
        self.ended.append(kwargs)


class FakeTracer:
    enabled = True

    def __init__(self):
        self.started, self.trace = [], FakeTrace()

    def start(self, **kwargs):
        self.started.append(kwargs)
        return self.trace


def make_app(store, tracer=None):
    runtime = McpRuntime(
        store=store,
        verifier=TokenVerifier(store),
        recorder=CallRecorder(store),
        limiter=McpLimiter(),
    )
    return SimpleNamespace(state=SimpleNamespace(mcp_runtime=runtime, tracer=tracer)), runtime


def with_user(user_id="u1"):
    return auth._user.set(auth.McpUser(user_id, "a@b.c", "key-1", 7))


async def test_run_sql_concurrency_limit_rejects_third_call(mcp_store):
    fake_app, rt = make_app(mcp_store)
    settings = Settings(mcp_run_sql_concurrency=2, mcp_rate_limit_per_minute=100)
    gate = asyncio.Event()

    async def run_sql(sql: str):
        await gate.wait()
        return {"rowCount": 1}

    wrapped = wrap_tool(run_sql, "run_sql", fake_app, lambda: settings)
    token = with_user()
    try:
        first = asyncio.create_task(wrapped(sql="a"))
        second = asyncio.create_task(wrapped(sql="b"))
        await asyncio.sleep(0.05)
        with pytest.raises(ToolError, match="동시에 2개"):
            await wrapped(sql="c")
        gate.set()
        await asyncio.gather(first, second)
        assert await wrapped(sql="d") == {"rowCount": 1}  # 자리가 반환되었다
    finally:
        auth._user.reset(token)
    await rt.recorder.drain()
    assert sorted(c.status for c in mcp_store.calls) == [
        "rejected",
        "succeeded",
        "succeeded",
        "succeeded",
    ]


async def test_concurrency_limit_applies_only_to_run_sql_and_per_user(mcp_store):
    fake_app, rt = make_app(mcp_store)
    settings = Settings(mcp_run_sql_concurrency=1, mcp_rate_limit_per_minute=100)
    gate = asyncio.Event()

    async def slow(**kwargs):
        await gate.wait()
        return {}

    run_sql = wrap_tool(slow, "run_sql", fake_app, lambda: settings)
    other = wrap_tool(slow, "get_overview", fake_app, lambda: settings)
    t = with_user("u1")
    held = asyncio.create_task(run_sql(sql="a"))
    await asyncio.sleep(0.05)
    auth._user.reset(t)

    t = with_user("u1")
    extra = asyncio.create_task(other())  # 다른 tool 은 제한받지 않는다
    auth._user.reset(t)
    t = with_user("u2")
    peer = asyncio.create_task(run_sql(sql="b"))  # 다른 사용자도 제한받지 않는다
    auth._user.reset(t)
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(held, extra, peer)
    await rt.recorder.drain()
    assert [c.status for c in mcp_store.calls] == ["succeeded"] * 3


async def test_trace_gets_tool_user_sql_rows_and_duration(mcp_store):
    tracer = FakeTracer()
    fake_app, rt = make_app(mcp_store, tracer)

    async def run_sql(sql: str):
        return {"rowCount": 5, "sql": sql + " LIMIT 1000"}

    wrapped = wrap_tool(run_sql, "run_sql", fake_app, lambda: Settings())
    token = with_user("u-9")
    try:
        await wrapped(sql=SQL)
    finally:
        auth._user.reset(token)
    await rt.recorder.drain()

    assert tracer.started[0]["name"] == "mcp.run_sql" and tracer.started[0]["user_id"] == "u-9"
    name, span = tracer.trace.spans[0]
    assert name == "run_sql"
    meta = span["metadata"]
    assert meta["userId"] == "u-9" and meta["rowCount"] == 5 and meta["sql"].endswith("LIMIT 1000")
    assert meta["durationMs"] >= 0 and span["error"] is None
    assert tracer.trace.ended[0]["status"] == "succeeded"


async def test_metrics_observe_each_status(mcp_store):
    fake_app, rt = make_app(mcp_store)
    settings = Settings(mcp_rate_limit_per_minute=100)

    async def ok():
        return {"rows": [1, 2, 3]}

    async def bad():
        raise ToolError("nope")

    wrapped_ok = wrap_tool(ok, "metric_ok", fake_app, lambda: settings)
    wrapped_bad = wrap_tool(bad, "metric_bad", fake_app, lambda: settings)
    token = with_user()
    try:
        await wrapped_ok()
        with pytest.raises(ToolError):
            await wrapped_bad()
    finally:
        auth._user.reset(token)
    assert sample("metric_ok", "succeeded") == 1 and count("metric_ok") == 1
    assert sample("metric_bad", "tool_error") == 1 and count("metric_bad") == 1
    await rt.recorder.drain()
    assert {c.tool: c.row_count for c in mcp_store.calls} == {"metric_ok": 3, "metric_bad": None}


def test_row_count_of():
    assert row_count_of({"rowCount": 9, "rows": [1]}) == 9
    assert row_count_of({"documents": [1, 2]}) == 2
    assert row_count_of(SimpleNamespace(structured_content={"pages": [1, 2, 3], "x": 1})) == 3
    assert row_count_of({"a": 1}) is None
    assert row_count_of("text") is None


# --- 제한기 단위 -------------------------------------------------------------


def test_rate_window_slides_with_clock():
    from app.mcp.limits import RateLimited

    now = [0.0]
    limiter = McpLimiter(clock=lambda: now[0])
    for _ in range(3):
        limiter.check_rate("u", 3)
    with pytest.raises(RateLimited, match="60초"):
        limiter.check_rate("u", 3)
    now[0] = 61
    limiter.check_rate("u", 3)  # 창이 지나면 다시 허용된다
