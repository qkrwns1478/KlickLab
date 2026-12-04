import time
from dataclasses import dataclass, field

import jwt
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app
from app.sql.executor import QueryResult, SQLExecutionError

SECRET = "test-secret-test-secret-test-secret-0123"
ORIGIN = "http://localhost:3000"
SQL = "SELECT summary_date, visitors FROM agg_daily_users"


@dataclass
class FakeExecutor:
    results: list = field(default_factory=list)  # QueryResult 또는 SQLExecutionError
    executed: list = field(default_factory=list)
    params: list = field(default_factory=list)  # execute 마다 넘어온 params

    def execute(self, sql, sdk_key, **kwargs):
        self.executed.append((sql, sdk_key))
        self.params.append(kwargs.get("params"))
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


def _token(**claims) -> str:
    payload = {"userId": "u1", "email": "a@b.c", "sdk_key": "key-1", "exp": time.time() + 60}
    payload.update(claims)
    return jwt.encode(payload, SECRET, algorithm="HS256")


def _auth(**claims) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(**claims)}"}


_HEADERS = {"Accept": "application/json, text/event-stream"}
_seq = iter(range(1, 10_000))


def rpc(client, method, params=None, *, headers=None, path="/mcp/"):
    body = {"jsonrpc": "2.0", "id": next(_seq), "method": method, "params": params or {}}
    return client.post(path, json=body, headers={**_HEADERS, **(headers or {})})


def call(client, name, arguments, *, headers=None, path="/mcp/"):
    params = {"name": name, "arguments": arguments}
    r = rpc(client, "tools/call", params, headers=headers or _auth(), path=path)
    assert r.status_code == 200, r.text
    return r.json()["result"]


@pytest.fixture
def executor():
    return FakeExecutor()


@pytest.fixture
def client(executor):
    app.dependency_overrides[get_settings] = lambda: Settings(
        jwt_secret=SECRET, cors_allowed_origins=ORIGIN, mcp_tool_result_rows=5
    )
    with TestClient(app) as c:  # lifespan 이 state 를 초기화하므로 그 뒤에 가짜를 꽂는다
        app.state.executor = executor
        yield c
        app.state.executor = None  # 가짜는 닫지 않는다
    app.dependency_overrides.clear()


def test_requires_bearer_token(client):
    r = rpc(client, "tools/list")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_rejects_invalid_token(client):
    bad = jwt.encode({"sdk_key": "k"}, "x" * 40, algorithm="HS256")
    r = rpc(client, "tools/list", headers={"Authorization": f"Bearer {bad}"})
    assert r.status_code == 401
    assert rpc(client, "tools/list", headers=_auth(sdk_key="")).status_code == 401


def test_rejects_disallowed_origin(client):
    r = rpc(client, "tools/list", headers={**_auth(), "Origin": "https://evil.example"})
    assert r.status_code == 403


def test_allows_listed_origin_and_missing_origin(client):
    assert rpc(client, "tools/list", headers={**_auth(), "Origin": ORIGIN}).status_code == 200
    assert rpc(client, "tools/list", headers=_auth()).status_code == 200


def test_initialize_and_list_tools(client):
    init = rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
        headers=_auth(),
    )
    assert init.status_code == 200
    assert init.json()["result"]["serverInfo"]["name"] == "klicklab"

    tools = rpc(client, "tools/list", headers=_auth()).json()["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert set(by_name) == {
        "search_knowledge",
        "describe_table",
        "run_sql",
        "get_overview",
        "get_page_stats",
        "get_traffic_sources",
        "get_funnel_conversion",
        "get_dropoff_summary",
        "compare_periods",
        "get_kpi_report",
    }
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)
    assert all(t["annotations"]["destructiveHint"] is False for t in tools)
    # sdk_key 는 인자로 노출되지 않는다
    assert all("sdk_key" not in t["inputSchema"]["properties"] for t in tools)
    assert "search_knowledge" in by_name["run_sql"]["description"]


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_both_paths_work_without_redirect(client, path):
    r = rpc(client, "tools/list", headers=_auth(), path=path)
    assert r.status_code == 200
    assert len(r.json()["result"]["tools"]) == 10


def test_run_sql_uses_sdk_key_from_token(client, executor):
    executor.results.append(
        QueryResult(["summary_date", "visitors"], [["2026-12-01", 3]], 1, False, 7)
    )
    result = call(client, "run_sql", {"sql": SQL}, headers=_auth(sdk_key="tenant-A"))

    assert not result.get("isError")
    assert executor.executed[0][1] == "tenant-A"
    data = result["structuredContent"]
    assert data["columns"] == ["summary_date", "visitors"]
    assert data["rows"] == [["2026-12-01", 3]]
    assert data["rowCount"] == 1
    assert data["truncated"] is False
    assert data["elapsedMs"] == 7
    assert "LIMIT" in data["sql"] and data["limitApplied"] is True
    assert "note" not in data


def test_each_request_uses_its_own_tenant(client, executor):
    for key in ("tenant-A", "tenant-B"):
        executor.results.append(QueryResult(["v"], [[1]], 1, False, 1))
        call(client, "run_sql", {"sql": SQL}, headers=_auth(sdk_key=key))
    assert [k for _, k in executor.executed] == ["tenant-A", "tenant-B"]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM events",
        "SELECT email FROM users",
        "SELECT count(*) FROM events",  # 시간 조건 누락
    ],
)
def test_guard_violation_is_tool_error(client, executor, sql):
    result = call(client, "run_sql", {"sql": sql})
    assert result["isError"] is True
    assert result["content"][0]["text"]
    assert executor.executed == []


def test_execution_error_is_tool_error(client, executor):
    executor.results.append(SQLExecutionError("timeout", "쿼리 시간이 초과되었습니다."))
    result = call(client, "run_sql", {"sql": SQL})
    assert result["isError"] is True
    assert "초과" in result["content"][0]["text"]


def test_rows_over_limit_are_cut_with_note(client, executor):
    rows = [[f"d{i}", i + 0.123456789] for i in range(12)]
    executor.results.append(QueryResult(["d", "v"], rows, 12, False, 3))
    data = call(client, "run_sql", {"sql": SQL})["structuredContent"]

    assert len(data["rows"]) == 5  # mcp_tool_result_rows
    assert data["rows"][0] == ["d0", 0.123457]  # 소수는 유효숫자 6자리
    assert data["rowCount"] == 12
    assert data["truncated"] is True
    assert "12행 중 앞 5행" in data["note"]


def test_describe_table(client, executor):
    executor.results += [
        QueryResult(
            ["column_name", "data_type"], [["summary_date", "date"], ["v", "integer"]], 2, False, 1
        ),
        QueryResult(["summary_date", "v"], [["2026-12-01", 1]], 1, False, 1),
    ]
    result = call(
        client, "describe_table", {"table": "agg_daily_users"}, headers=_auth(sdk_key="t")
    )
    data = result["structuredContent"]
    assert data["table"] == "agg_daily_users"
    assert data["columns"][0] == {"name": "summary_date", "type": "date"}
    assert "ok" not in data
    assert {k for _, k in executor.executed} == {"t"}


def test_describe_table_rejects_unknown_table(client, executor):
    result = call(client, "describe_table", {"table": "users"})
    assert result["isError"] is True
    assert "users" in result["content"][0]["text"]
    assert executor.executed == []


def test_search_knowledge(client, monkeypatch):
    from app.knowledge.retriever import Hit

    class FakeRetriever:
        def search(self, query, *, kinds=None, k=5):
            assert kinds == ["metric"]
            return [
                Hit(
                    kind="metric",
                    name="bounce_rate",
                    title="이탈률",
                    content="이탈 세션 / 세션",
                    score=1.0,
                )
            ]

    monkeypatch.setattr(
        "app.mcp.tools.explore.get_shared_retriever", lambda settings: FakeRetriever()
    )
    result = call(client, "search_knowledge", {"query": "이탈률", "kind": "metric"})
    docs = result["structuredContent"]["documents"]
    assert docs[0]["name"] == "bounce_rate"


def test_search_knowledge_rejects_unknown_kind(client):
    result = call(client, "search_knowledge", {"query": "x", "kind": "bogus"})
    assert result["isError"] is True


def test_rest_endpoints_still_work_alongside_mcp(client):
    assert client.get("/agent/health").json() == {"status": "ok"}
