"""정형 지표 tool 단위 테스트 (DB 없이 가짜 executor 로 확인한다)."""

# ruff: noqa: F811  (client·executor 픽스처를 test_mcp_server 에서 가져와 쓴다)
from datetime import date

import pytest

from app.sql.executor import QueryResult, SQLExecutionError
from tests.test_mcp_server import (  # noqa: F401  (client 픽스처가 executor 를 쓴다)
    FakeExecutor,
    _auth,
    call,
    client,
    executor,
    rpc,
)

TOOLS = [
    "get_overview",
    "get_page_stats",
    "get_traffic_sources",
    "get_funnel_conversion",
    "get_dropoff_summary",
    "compare_periods",
    "get_kpi_report",
]
START, END = "2026-11-02", "2026-12-04"
EVIL = "/x'; DROP TABLE users; --"

OVERVIEW_COLUMNS = [
    "unique_visitors",
    "visitor_days",
    "user_sessions",
    "session_duration_sum",
    "sessions",
    "bounced_sessions",
    "conversions",
    "revenue",
    "funnel_visits",
    "funnel_engaged",
    "funnel_converted",
    "data_through",
    "metric_days",
    "new_visitors",
    "existing_visitors",
]


def qr(columns, *rows):
    return QueryResult(list(columns), [list(r) for r in rows], len(rows), False, 1)


def overview_result(*, sessions=1000, visitors=400):
    return qr(
        OVERVIEW_COLUMNS,
        [visitors, 450, sessions, sessions * 80, sessions, 200, 50, 1_500_000, 400, 320, 40]
        + ["2026-12-04", 10, 300, 100],
    )


def ok(result):
    assert not result.get("isError"), result
    return result


def err(result):
    assert result["isError"] is True
    return result["content"][0]["text"]


def valid_args(tool):
    base = {"start_date": START, "end_date": END}
    return {
        "get_overview": base,
        "get_page_stats": base,
        "get_traffic_sources": base,
        "get_funnel_conversion": {**base, "steps": ["/cart", "/checkout"]},
        "get_dropoff_summary": base,
        "compare_periods": {
            "metric": "sessions",
            "start_date": START,
            "end_date": END,
            "compare_start_date": "2026-09-30",
            "compare_end_date": "2026-11-01",
        },
        "get_kpi_report": base,
    }[tool]


def test_tools_are_listed_with_read_only_annotations(client):
    tools = rpc(client, "tools/list", headers=_auth()).json()["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert set(TOOLS) <= set(by_name)
    for name in TOOLS:
        tool = by_name[name]
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert "sdk_key" not in tool["inputSchema"]["properties"]
        # 배치 집계라 최근 날짜가 늦게 반영될 수 있다는 안내
        assert "배치" in tool["description"]


def test_server_instructions_prefer_structured_tools(client):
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
    text = init.json()["result"]["instructions"]
    assert "정형 tool" in text and "run_sql" in text
    assert text.index("정형 tool") < text.index("run_sql")


# ---------------------------------------------------------------------------
# 입력 검증: DB 에 닿기 전에 isError 로 끝난다
# ---------------------------------------------------------------------------

RANGE_TOOLS = [t for t in TOOLS if t != "compare_periods"]


@pytest.mark.parametrize("tool", RANGE_TOOLS)
@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        ("2026/11/02", END, "YYYY-MM-DD"),
        ("20261102", END, "YYYY-MM-DD"),
        (START, "2026-12-4", "YYYY-MM-DD"),
        ("2026-02-30", END, "존재하지 않는"),
        ("2026-12-05", "2026-12-04", "늦다"),
        ("2025-11-01", "2026-12-04", "366"),  # 399일
    ],
)
def test_invalid_dates_are_tool_errors(client, executor, tool, start, end, message):
    args = {**valid_args(tool), "start_date": start, "end_date": end}
    assert message in err(call(client, tool, args))
    assert executor.executed == []


def test_366_days_is_allowed_and_367_is_not(client, executor):
    executor.results.append(overview_result())
    ok(call(client, "get_overview", {"start_date": "2025-12-04", "end_date": "2026-12-04"}))
    result = call(client, "get_overview", {"start_date": "2025-12-03", "end_date": "2026-12-04"})
    assert "366" in err(result)


@pytest.mark.parametrize("tool", ["get_page_stats", "get_traffic_sources", "get_dropoff_summary"])
@pytest.mark.parametrize("limit", [0, -1, 101, 1000])
def test_limit_out_of_range_is_tool_error(client, executor, tool, limit):
    result = call(client, tool, {**valid_args(tool), "limit": limit})
    assert "limit" in err(result)
    assert executor.executed == []


@pytest.mark.parametrize("steps", [[], ["/cart"], [f"/p{i}" for i in range(11)]])
def test_steps_count_is_validated(client, executor, steps):
    result = call(
        client, "get_funnel_conversion", {**valid_args("get_funnel_conversion"), "steps": steps}
    )
    assert "steps" in err(result)
    assert executor.executed == []


def test_steps_must_be_paths(client, executor):
    args = {**valid_args("get_funnel_conversion"), "steps": ["/cart", "checkout"]}
    assert "checkout" in err(call(client, "get_funnel_conversion", args))
    assert executor.executed == []


@pytest.mark.parametrize(
    ("tool", "extra"),
    [
        ("get_page_stats", {"sort_by": "revenue"}),
        ("get_traffic_sources", {"group_by": "country"}),
        ("compare_periods", {"metric": "nonexistent"}),
        ("compare_periods", {"group_by": "country"}),
    ],
)
def test_unknown_enum_values_are_tool_errors(client, executor, tool, extra):
    assert call(client, tool, {**valid_args(tool), **extra})["isError"] is True
    assert executor.executed == []


def test_compare_periods_validates_both_ranges(client, executor):
    args = {**valid_args("compare_periods"), "compare_start_date": "2025-01-01"}
    assert "366" in err(call(client, "compare_periods", args))
    args = {**valid_args("compare_periods"), "compare_end_date": "11/01"}
    assert "compare_end_date" in err(call(client, "compare_periods", args))
    assert executor.executed == []


@pytest.mark.parametrize(
    ("metric", "group_by", "reason"),
    [
        ("visitors", "channel", "전체와 맞지 않"),
        ("exit_rate", "channel", "agg_page_daily"),
        ("page_views", "campaign", "agg_page_daily"),
        ("sessions", "page", "agg_traffic_hourly"),
        ("avg_session_duration", "page", "group_by"),
    ],
)
def test_unsupported_metric_group_combinations_explain_why(
    client, executor, metric, group_by, reason
):
    args = {**valid_args("compare_periods"), "metric": metric, "group_by": group_by}
    text = err(call(client, "compare_periods", args))
    assert reason in text and "가능한 group_by" in text
    assert executor.executed == []


# ---------------------------------------------------------------------------
# 바인드 파라미터: 사용자 입력은 SQL 문자열에 들어가지 않는다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["get_page_stats", "get_traffic_sources", "get_dropoff_summary"])
def test_limit_and_dates_are_bound_not_inlined(client, executor, tool):
    executor.results += [qr(["page_path"])] * 2
    ok(call(client, tool, {**valid_args(tool), "limit": 37}))
    for sql, params in zip(executor.executed, executor.params, strict=True):
        assert "2026-11-02" not in sql[0] and "2026-12-04" not in sql[0]
        assert "37" not in sql[0]
        assert params["start"] == date(2026, 11, 2)
        assert params["end"] == date(2026, 12, 4)
        assert params["limit"] == 37


def test_overview_dates_are_bound(client, executor):
    executor.results.append(overview_result())
    ok(call(client, "get_overview", valid_args("get_overview")))
    sql = executor.executed[0][0]
    assert "2026-" not in sql
    assert executor.params[0] == {"start": date(2026, 11, 2), "end": date(2026, 12, 4)}


def test_funnel_paths_are_bound_even_with_sql_metacharacters(client, executor):
    executor.results += [
        qr(["ord", "source", "target", "sessions"], [1, "/cart", EVIL, 0]),
        qr(["page_path", "sessions", "page_views"]),
        qr(["event_name", "event_count"]),
    ]
    args = {**valid_args("get_funnel_conversion"), "steps": ["/cart", EVIL]}
    ok(call(client, "get_funnel_conversion", args))
    assert all("DROP" not in sql and "/cart" not in sql for sql, _ in executor.executed)
    assert executor.params[0]["sources"] == ["/cart"] and executor.params[0]["targets"] == [EVIL]
    assert executor.params[1]["steps"] == ["/cart", EVIL]


@pytest.mark.parametrize("sort_by", ["views", "bounce_rate", "exit_rate", "avg_time"])
def test_sort_key_is_chosen_from_whitelist(client, executor, sort_by):
    executor.results.append(qr(["page_path"]))
    ok(call(client, "get_page_stats", {**valid_args("get_page_stats"), "sort_by": sort_by}))
    sql = executor.executed[0][0]
    from app.mcp.tools.metric_sql import PAGE_SORT

    assert f"ORDER BY {PAGE_SORT[sort_by]} DESC" in sql
    assert "%(sort_by)s" not in sql and f"'{sort_by}'" not in sql


def test_compare_group_expression_comes_from_whitelist(client, executor):
    executor.results.append(qr(["grp"]))
    args = {**valid_args("compare_periods"), "group_by": "campaign", "limit": 5}
    ok(call(client, "compare_periods", args))
    sql, params = executor.executed[0][0], executor.params[0]
    assert "traffic_campaign" in sql and "campaign'" not in sql.replace("traffic_campaign", "")
    assert params["base_start"] == date(2026, 11, 2) and params["cmp_end"] == date(2026, 11, 1)
    assert params["limit"] == 5


EMPTY_RESULTS = {
    "get_overview": lambda: [overview_result()],
    "get_page_stats": lambda: [qr(["x"])],
    "get_traffic_sources": lambda: [qr(["x"])],
    "get_funnel_conversion": lambda: [qr(["x"])] * 3,
    "get_dropoff_summary": lambda: [qr(["x"])] * 2,
    "compare_periods": lambda: [qr(["x"])],
    "get_kpi_report": lambda: [qr(["x"])] * 3 + [overview_result()] * 2 + [qr(["x"])] * 4,
}


@pytest.mark.parametrize("tool", TOOLS)
def test_sdk_key_comes_from_token(client, executor, tool):
    executor.results += EMPTY_RESULTS[tool]()
    ok(call(client, tool, valid_args(tool), headers=_auth(sdk_key="tenant-X")))
    assert executor.executed
    assert {key for _, key in executor.executed} == {"tenant-X"}
    assert all("sdk_key" not in sql for sql, _ in executor.executed)


def test_execution_error_becomes_tool_error(client, executor):
    executor.results.append(SQLExecutionError("timeout", "쿼리 시간이 초과되었습니다."))
    assert "초과" in err(call(client, "get_page_stats", valid_args("get_page_stats")))


# ---------------------------------------------------------------------------
# 출력: 요약 텍스트 + structuredContent
# ---------------------------------------------------------------------------


def test_overview_output(client, executor):
    executor.results.append(overview_result())
    result = ok(call(client, "get_overview", valid_args("get_overview")))
    data = result["structuredContent"]

    assert data["unique_visitors"] == 400
    assert data["daily_visitors_sum"] == 450
    assert data["sessions"] == 1000
    assert data["avg_session_seconds"] == 80
    assert data["bounce_rate"] == 20  # 200 / 1000
    assert data["engagement_rate"] == 80  # 320 / 400
    assert data["conversion_rate"] == 5  # 50 / 1000
    assert data["visitor_conversion_rate"] == 10  # 40 / 400
    assert data["new_visitor_rate"] == 75
    assert data["data_through"] == "2026-12-04"
    text = result["content"][0]["text"]
    assert "400명" in text and "20%" in text and "2026-12-04" in text
    assert not text.lstrip().startswith("{")  # JSON 덤프가 아니라 요약이다


def test_overview_without_data_says_so(client, executor):
    row = overview_result(sessions=0, visitors=0)
    row.rows[0][4:11] = [0] * 7  # sessions ~ funnel_converted
    row.rows[0][2:4] = [0, 0]
    row.rows[0][11] = None
    executor.results.append(row)
    result = ok(call(client, "get_overview", valid_args("get_overview")))
    assert result["structuredContent"]["bounce_rate"] is None
    assert "데이터가 없다" in result["content"][0]["text"]


def test_page_stats_output_rounds_rates(client, executor):
    executor.results.append(
        qr(
            [
                "page_path",
                "page_views",
                "sessions",
                "exits",
                "time_on_page_sum",
                "landing_sessions",
                "bounced_sessions",
            ],
            ["/cart", 3, 3, 1, 100.0, 7, 1],
            ["/faq", 10, 9, 5, 12.5, None, None],
        )
    )
    result = ok(call(client, "get_page_stats", {**valid_args("get_page_stats"), "limit": 2}))
    pages = result["structuredContent"]["pages"]
    assert pages[0]["exit_rate"] == 33.333
    assert pages[0]["avg_time_on_page"] == 33.333
    assert pages[0]["bounce_rate"] == 14.286
    assert pages[1]["bounce_rate"] is None  # 랜딩 세션이 없다
    assert pages[1]["exit_rate"] == 50
    assert "/cart" in result["content"][0]["text"]


def test_traffic_sources_output(client, executor):
    columns = [
        "grp",
        "users",
        "sessions",
        "bounced_sessions",
        "conversions",
        "revenue",
        "funnel_visits",
        "funnel_engaged",
        "funnel_converted",
        "total_sessions",
    ]
    executor.results.append(
        qr(
            columns,
            ["direct", 80, 100, 20, 10, 5000, 80, 60, 8, 400],
            ["naver", 150, 300, 30, 6, 1000, 150, 120, 5, 400],
        )
    )
    args = {**valid_args("get_traffic_sources"), "group_by": "campaign"}
    result = ok(call(client, "get_traffic_sources", args))
    data = result["structuredContent"]
    assert data["group_by"] == "campaign" and data["total_sessions"] == 400
    assert data["sources"][0] == {
        "group": "direct",
        "sessions": 100,
        "session_share": 25,
        "users": 80,
        "bounce_rate": 20,
        "engagement_rate": 75,
        "conversions": 10,
        "conversion_rate": 10,
        "revenue": 5000,
    }
    assert "direct" in result["content"][0]["text"]


def test_funnel_output(client, executor):
    executor.results += [
        qr(
            ["ord", "source", "target", "sessions"],
            [1, "/cart", "/checkout", 40],
            [2, "/checkout", "/done", 10],
        ),
        qr(
            ["page_path", "sessions", "page_views"],
            ["/cart", 100, 120],
            ["/checkout", 50, 60],
        ),
        qr(["event_name", "event_count"], ["is_payment", 12]),
    ]
    args = {**valid_args("get_funnel_conversion"), "steps": ["/cart", "/checkout", "/done"]}
    result = ok(call(client, "get_funnel_conversion", args))
    steps = result["structuredContent"]["steps"]
    assert [s["transition_rate"] for s in steps] == [40, 20, None]  # 40/100, 10/50
    assert steps[2]["sessions"] == 0 and steps[2]["next_page"] is None
    assert result["structuredContent"]["active_conversion_events"] == [
        {"event_name": "is_payment", "event_count": 12}
    ]
    assert "40%" in result["content"][0]["text"]


def test_dropoff_output(client, executor):
    executor.results += [
        qr(["page_path", "page_views", "exits"], ["/orders", 200, 130]),
        qr(["page_path", "sessions", "total_sessions"], ["/products", 30, 120]),
    ]
    result = ok(call(client, "get_dropoff_summary", valid_args("get_dropoff_summary")))
    data = result["structuredContent"]
    assert data["exit_pages"][0]["exit_rate"] == 65
    assert data["ending_pages"][0]["session_share"] == 25
    assert data["sessions_with_path"] == 120
    assert "/orders" in result["content"][0]["text"]


def test_compare_periods_output(client, executor):
    executor.results.append(
        qr(
            ["grp", "n_base", "n_cmp", "d_base", "d_cmp"],
            ["direct", 30, 10, 100, 100],
            ["naver", 5, 0, 0, 50],
        )
    )
    args = {**valid_args("compare_periods"), "metric": "bounce_rate", "group_by": "channel"}
    result = ok(call(client, "compare_periods", args))
    rows = result["structuredContent"]["rows"]
    assert rows[0] == {
        "group": "direct",
        "base": 30,
        "compare": 10,
        "change": 20,
        "change_pct": 200,
    }
    assert rows[1]["base"] is None and rows[1]["compare"] == 0  # 기준 기간 분모 0
    assert rows[1]["change"] is None
    assert result["structuredContent"]["unit"] == "%"
    assert "%p" in result["content"][0]["text"]


def test_compare_periods_without_group_has_single_row(client, executor):
    executor.results.append(qr(["grp", "n_base", "n_cmp"], [None, 120, 100]))
    result = ok(call(client, "compare_periods", valid_args("compare_periods")))
    assert result["structuredContent"]["rows"] == [
        {"group": None, "base": 120, "compare": 100, "change": 20, "change_pct": 20}
    ]
    assert "limit" not in executor.params[0]
    assert "전체" in result["content"][0]["text"]


def test_kpi_report_returns_markdown_and_data(client, executor):
    executor.results += [
        qr(
            ["ord", "source", "target", "sessions"],
            [1, "/cart", "/checkout", 4],
            [2, "/checkout", "/checkout/success", 2],
        ),
        qr(["page_path", "sessions", "page_views"], ["/cart", 10, 12], ["/checkout", 5, 6]),
        qr(["event_name", "event_count"], ["is_payment", 2]),
        overview_result(sessions=1000),
        overview_result(sessions=800),
        qr(
            [
                "page_path",
                "page_views",
                "sessions",
                "exits",
                "time_on_page_sum",
                "landing_sessions",
                "bounced_sessions",
            ],
            ["/", 100, 90, 25, 1500.0, 50, 10],
        ),
        qr(
            [
                "grp",
                "users",
                "sessions",
                "bounced_sessions",
                "conversions",
                "revenue",
                "funnel_visits",
                "funnel_engaged",
                "funnel_converted",
                "total_sessions",
            ],
            ["direct", 10, 20, 2, 1, 100, 10, 8, 1, 20],
        ),
        qr(["page_path", "page_views", "exits"], ["/orders", 10, 6]),
        qr(["page_path", "sessions", "total_sessions"], ["/", 3, 9]),
    ]
    result = ok(call(client, "get_kpi_report", valid_args("get_kpi_report")))
    text = result["content"][0]["text"]
    data = result["structuredContent"]

    assert text.startswith("# KlickLab KPI 리포트")
    assert "## 핵심 지표" in text and "| 세션 | 1,000건 | 800건 | +25.0% |" in text
    assert "## 인기 페이지" in text and "| / | 100 |" in text
    assert "## 유입 채널" in text and "direct" in text
    assert "## 퍼널 (/cart -> /checkout -> /checkout/success)" in text
    # 비교 기간은 같은 길이의 바로 앞 기간이다 (33일)
    assert data["previous_period"] == {
        "start_date": "2026-09-30",
        "end_date": "2026-11-01",
        "days": 33,
    }
    assert data["overview"]["sessions"] == 1000 and data["previous_overview"]["sessions"] == 800
    assert data["top_pages"][0]["page_path"] == "/"
    assert data["funnel"]["steps"][0]["transition_rate"] == 40
    # 모든 조회가 바인드 파라미터를 썼다
    assert all(p is not None for p in executor.params)


def test_kpi_report_omits_funnel_without_data(client, executor):
    executor.results += [
        qr(
            ["ord", "source", "target", "sessions"],
            [1, "/cart", "/checkout", 0],
            [2, "/checkout", "/checkout/success", 0],
        ),
        qr(["page_path", "sessions", "page_views"]),
        qr(["event_name", "event_count"]),
        overview_result(),
        overview_result(),
        qr(
            [
                "page_path",
                "page_views",
                "sessions",
                "exits",
                "time_on_page_sum",
                "landing_sessions",
                "bounced_sessions",
            ]
        ),
        qr(["grp", "total_sessions"]),
        qr(["page_path", "page_views", "exits"]),
        qr(["page_path", "sessions", "total_sessions"]),
    ]
    result = ok(call(client, "get_kpi_report", valid_args("get_kpi_report")))
    assert result["structuredContent"]["funnel"] is None
    assert "## 퍼널" not in result["content"][0]["text"]
