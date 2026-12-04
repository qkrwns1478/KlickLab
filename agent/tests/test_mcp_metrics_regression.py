"""정형 지표 tool 과 대시보드 API(백엔드)의 값이 같은지 seed 데이터로 비교하는 회귀 테스트.

실제 DB 와 백엔드가 필요하다. 환경이 없으면 기존 DB 테스트(test_executor.py)처럼 skip 한다.

* DB: DB_HOST / DB_PORT / DB_RO_PASSWORD / DB_RW_PASSWORD (Settings 와 같다).
  연결되지 않거나 데모 seed
  (sdk_key klicklab-demo-sdk-key-0001, 2026-11-02 ~ 2026-12-04 집계 완료)가 없으면 skip.
* 대시보드 비교: BACKEND_URL (예 http://localhost:4000) 이 있어야 한다. 로그인 계정은 DEMO_EMAIL /
  DEMO_PASSWORD (기본 demo@klicklab.dev / demo1234!). 백엔드가 응답하지 않으면 skip.

tool 과 대시보드 API 의 대응
  get_overview          GET /api/overview/user-stats (sessions, activeUsers, avgSessionDuration)
                        GET /api/engagement/revisit (dau / wau / mau = 기간 안 순 방문자)
                        GET /api/acquisition/funnel-conversion (참여율·방문자 전환율 분모/분자)
                        GET /api/overview/event-stats (is_payment + is_signup = 전환 수)
                        GET /api/acquisition/landing-pages (랜딩 페이지 이탈률)
  get_page_stats        GET /api/overview/page-stats, /api/engagement/exit-rate,
                        /api/engagement/page-times,
                        /api/acquisition/landing-pages
  get_traffic_sources   GET /api/acquisition/top-channels, /api/acquisition/campaigns
  get_funnel_conversion GET /api/funnel/path/next, POST /api/funnel/path/multi-step,
                        GET /api/overview/event-stats (전환 이벤트 발생 수)
  get_dropoff_summary   GET /api/engagement/exit-rate, /api/stats/dropoff-summary(오늘),
                        GET /api/stats/sankey-paths?type=url (세션 마지막 페이지)
  compare_periods       GET /api/engagement/revisit, /api/overview/user-stats,
                        /api/engagement/page-views, /api/acquisition/campaigns (기간별 두 번 호출)
  get_kpi_report        GET /api/report/kpi-report (visitors·conversions 섹션 합계)

대시보드와 정의가 달라 비교하지 않는 값은 보고서에 따로 적었다 (예: /api/overview/user-stats 의
conversionRate 는 세션/사용자 비율이라 전환율이 아니다).
"""

import os
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.main import app
from app.mcp.tools.metrics import MetricQueries, build_kpi_report
from app.sql.executor import build_executor
from tests.test_mcp_server import SECRET, _auth, call

DEMO_KEY = "klicklab-demo-sdk-key-0001"
START, END = date(2026, 11, 2), date(2026, 12, 4)
WEEK = (END - timedelta(days=6), END)
PREV_WEEK = (END - timedelta(days=13), END - timedelta(days=7))


def _params(start: date, end: date, **extra) -> dict:
    return {"startDate": start.isoformat(), "endDate": end.isoformat(), **extra}


# ---------------------------------------------------------------------------
# 환경
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def db_executor():
    settings = Settings()
    dsn = settings.dsn(read_only=True)
    try:
        psycopg.connect(dsn, connect_timeout=2).close()
    except psycopg.Error:
        pytest.skip("읽기 전용 DB 연결 불가")
    ex = build_executor(dsn, token_dsn=settings.dsn(read_only=False), statement_timeout_ms=5000)
    count = ex.execute(
        "SELECT count(*) FROM agg_page_daily WHERE summary_date BETWEEN %(s)s AND %(e)s",
        DEMO_KEY,
        params={"s": START, "e": END},
    ).rows[0][0]
    if count == 0:
        ex.close()
        pytest.skip("데모 시드 없음")
    yield ex
    ex.close()


@pytest.fixture(scope="module")
def tools(db_executor):
    return MetricQueries(db_executor, DEMO_KEY)


@pytest.fixture(scope="module")
def api():
    base = os.environ.get("BACKEND_URL")
    if not base:
        pytest.skip("BACKEND_URL 없음 (대시보드 API 비교 생략)")
    client = httpx.Client(base_url=base, timeout=30)
    try:
        login = client.post(
            "/api/auth/login",
            json={
                "email": os.environ.get("DEMO_EMAIL", "demo@klicklab.dev"),
                "password": os.environ.get("DEMO_PASSWORD", "demo1234!"),
            },
        )
    except httpx.HTTPError:
        pytest.skip("백엔드 연결 불가")
    if login.status_code != 200:
        pytest.skip(f"백엔드 로그인 실패({login.status_code})")
    client.headers["Authorization"] = f"Bearer {login.json()['accessToken']}"

    def get(path: str, **params):
        r = client.get(path, params=params)
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:200]}"
        return r.json()

    get.client = client
    yield get
    client.close()


# ---------------------------------------------------------------------------
# get_overview
# ---------------------------------------------------------------------------


def test_overview_sessions_users_and_duration_match_user_stats(tools, api):
    o = tools.overview(START, END)
    stats = api("/api/overview/user-stats", **_params(START, END))["data"]
    assert o["sessions"] == stats["sessions"]
    assert o["daily_visitors_sum"] == stats["activeUsers"]
    assert o["avg_session_seconds"] == pytest.approx(stats["avgSessionDuration"], abs=0.5)


@pytest.mark.parametrize(("days", "key"), [(1, "dau"), (7, "wau"), (30, "mau")])
def test_unique_visitors_match_revisit(tools, api, days, key):
    o = tools.overview(END - timedelta(days=days - 1), END)
    revisit = api("/api/engagement/revisit", **_params(END, END))
    assert o["unique_visitors"] == revisit[0][key]


def test_engagement_and_conversion_match_acquisition_funnel(tools, api):
    o = tools.overview(START, END)
    funnel = {
        r["step"]: r["users"]
        for r in api("/api/acquisition/funnel-conversion", **_params(START, END))
    }
    assert o["engagement_rate"] == pytest.approx(funnel["참여"] * 100 / funnel["방문"], abs=0.001)
    assert o["visitor_conversion_rate"] == pytest.approx(
        funnel["전환"] * 100 / funnel["방문"], abs=0.001
    )
    events = {
        e["event"]: e["count"]
        for e in api("/api/overview/event-stats", **_params(START, END, limit=100))["data"][
            "topEvents"
        ]
    }
    assert o["conversions"] == events["is_payment"] + events["is_signup"]


def test_landing_page_bounce_rate_matches_landing_pages(tools, api):
    pages = {p["page_path"]: p for p in tools.page_stats(START, END, "views", 100)["pages"]}
    landing = api("/api/acquisition/landing-pages", **_params(START, END))
    checked = 0
    for row in landing:
        page = pages.get(row["page"])
        if page is None:
            continue
        assert page["landing_sessions"] == row["sessions"], row["page"]
        # 대시보드는 정수로 반올림해 돌려준다
        assert page["bounce_rate"] == pytest.approx(row["bounce_rate"], abs=0.5), row["page"]
        checked += 1
    assert checked >= 5


# ---------------------------------------------------------------------------
# get_page_stats
# ---------------------------------------------------------------------------


def test_top_pages_by_views_match_overview_page_stats(tools, api):
    top = api("/api/overview/page-stats", **_params(START, END))["data"]["topPages"]
    mine = tools.page_stats(START, END, "views", 10)["pages"]
    assert [(p["page_path"], p["page_views"]) for p in mine] == [
        (r["page"], r["views"]) for r in top
    ]


def test_exit_rate_matches_engagement_exit_rate(tools, api):
    dash = {
        r["page_path"]: r
        for r in api("/api/engagement/exit-rate", **_params(START, END, limit=1000))
    }
    mine = {p["page_path"]: p for p in tools.page_stats(START, END, "exit_rate", 100)["pages"]}
    assert set(mine) == set(dash)
    for page, row in dash.items():
        assert mine[page]["page_views"] == row["page_views"], page
        assert mine[page]["exits"] == row["exits"], page
        assert mine[page]["exit_rate"] == pytest.approx(row["bounce_rate"], abs=0.01), page


def test_avg_time_matches_page_times(tools, api):
    dash = {
        r["page"]: r["averageTime"]
        for r in api("/api/engagement/page-times", **_params(START, END, limit=1000))
    }
    mine = {p["page_path"]: p for p in tools.page_stats(START, END, "avg_time", 100)["pages"]}
    assert set(mine) == set(dash)
    for page, avg in dash.items():
        assert mine[page]["avg_time_on_page"] == pytest.approx(avg, abs=0.05), (
            page
        )  # 대시보드는 소수 첫째 자리


def test_page_stats_are_sorted_by_requested_key(tools):
    for sort_by, key in [
        ("views", "page_views"),
        ("exit_rate", "exit_rate"),
        ("avg_time", "avg_time_on_page"),
    ]:
        values = [p[key] for p in tools.page_stats(START, END, sort_by, 30)["pages"]]
        assert values == sorted(values, reverse=True), sort_by
    bounce = [p["bounce_rate"] for p in tools.page_stats(START, END, "bounce_rate", 100)["pages"]]
    known = [b for b in bounce if b is not None]
    assert known == sorted(known, reverse=True)
    assert bounce[: len(known)] == known  # 랜딩 세션이 없는 페이지(null)는 뒤로 간다


# ---------------------------------------------------------------------------
# get_traffic_sources
# ---------------------------------------------------------------------------


def test_channels_match_top_channels(tools, api):
    mine = {s["group"]: s for s in tools.traffic_sources(START, END, "channel", 100)["sources"]}
    top = api("/api/acquisition/top-channels", **_params(START, END))
    assert len(top) >= 5
    for row in top:
        assert mine[row["channel"]]["users"] == row["users"], row["channel"]


def test_campaigns_match_campaigns(tools, api):
    mine = {s["group"]: s for s in tools.traffic_sources(START, END, "campaign", 100)["sources"]}
    rows = api("/api/acquisition/campaigns", **_params(START, END))
    assert len(rows) >= 3
    for row in rows:
        assert mine[row["campaign"]]["users"] == row["users"], row["campaign"]
        assert mine[row["campaign"]]["sessions"] == row["sessions"], row["campaign"]


@pytest.mark.parametrize("group_by", ["channel", "medium", "campaign"])
def test_group_totals_equal_overview_sessions(tools, group_by):
    data = tools.traffic_sources(START, END, group_by, 100)
    assert sum(s["sessions"] for s in data["sources"]) == tools.overview(START, END)["sessions"]
    assert data["total_sessions"] == tools.overview(START, END)["sessions"]


# ---------------------------------------------------------------------------
# get_funnel_conversion
# ---------------------------------------------------------------------------


def test_funnel_transitions_match_path_next(tools, api):
    steps = ["/cart", "/checkout", "/checkout/success"]
    funnel = tools.funnel(START, END, steps)["steps"]
    for step, nxt in zip(funnel[:-1], steps[1:], strict=True):
        rows = api(
            "/api/funnel/path/next",
            page=step["page_path"],
            **{"from": START.isoformat(), "to": END.isoformat(), "limit": 1000},
        )
        by_target = {r["target"]: r["sessions"] for r in rows}
        assert step["transition_sessions"] == by_target[nxt], step["page_path"]
        assert step["transition_rate"] is not None and 0 < step["transition_rate"] <= 100


def test_funnel_matches_multi_step_endpoint(tools, api):
    body = {
        "steps": ["/products", "/products/1"],
        "from": START.isoformat(),
        "to": END.isoformat(),
        "limit": 1000,
    }
    r = api.client.post("/api/funnel/path/multi-step", json=body)
    assert r.status_code == 200
    # 다단계 API 는 마지막 선택 페이지의 다음 단계를 돌려준다: /products/1 -> ...
    next_of_last = {row["target"]: row["sessions"] for row in r.json()}
    funnel = tools.funnel(START, END, ["/products/1", *list(next_of_last)[:1]])["steps"]
    assert funnel[0]["transition_sessions"] == next_of_last[funnel[0]["next_page"]]


def test_funnel_conversion_events_match_event_stats(tools, api):
    events = {
        e["event"]: e["count"]
        for e in api("/api/overview/event-stats", **_params(START, END, limit=100))["data"][
            "topEvents"
        ]
    }
    mine = {
        e["event_name"]: e["event_count"]
        for e in tools.funnel(START, END, ["/cart", "/checkout"])["active_conversion_events"]
    }
    assert mine and all(events[name] == count for name, count in mine.items())


# ---------------------------------------------------------------------------
# get_dropoff_summary
# ---------------------------------------------------------------------------


def test_dropoff_exit_pages_match_exit_rate(tools, api):
    dash = api("/api/engagement/exit-rate", **_params(START, END, limit=5))
    mine = tools.dropoff(START, END, 5)["exit_pages"]
    assert [p["page_path"] for p in mine] == [r["page_path"] for r in dash]
    for p, r in zip(mine, dash, strict=True):
        assert p["exit_rate"] == pytest.approx(r["bounce_rate"], abs=0.01)


def test_dropoff_today_matches_dropoff_summary(tools, api):
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    dash = api("/api/stats/dropoff-summary")["data"]
    if not dash:
        pytest.skip("오늘 집계 없음")
    mine = {p["page_path"]: p for p in tools.dropoff(today, today, 100)["exit_pages"]}
    for row in dash:
        assert mine[row["page"]]["exit_rate"] == pytest.approx(row["dropRate"], abs=0.05), row[
            "page"
        ]
    assert max(p["exit_rate"] for p in mine.values()) == pytest.approx(
        dash[0]["dropRate"], abs=0.05
    )


def test_ending_pages_match_sankey_paths(tools, api):
    day = END - timedelta(days=1)
    rows = api("/api/stats/sankey-paths", type="url", **_params(day, day))["data"]
    last = Counter(r["url_path"][-1] for r in rows if r["url_path"])
    mine = tools.dropoff(day, day, 100)
    assert mine["sessions_with_path"] == sum(last.values())
    assert {p["page_path"]: p["sessions"] for p in mine["ending_pages"]} == dict(last)


# ---------------------------------------------------------------------------
# compare_periods
# ---------------------------------------------------------------------------


def test_compare_visitors_match_weekly_revisit(tools, api):
    row = tools.compare("visitors", "none", WEEK, PREV_WEEK, 10)["rows"][0]
    now = api("/api/engagement/revisit", **_params(WEEK[1], WEEK[1]))[0]["wau"]
    before = api("/api/engagement/revisit", **_params(PREV_WEEK[1], PREV_WEEK[1]))[0]["wau"]
    assert (row["base"], row["compare"]) == (now, before)
    assert row["change"] == now - before


def test_compare_sessions_match_user_stats(tools, api):
    row = tools.compare("sessions", "none", WEEK, PREV_WEEK, 10)["rows"][0]
    for side, period in (("base", WEEK), ("compare", PREV_WEEK)):
        stats = api("/api/overview/user-stats", **_params(*period))["data"]
        assert row[side] == stats["sessions"], side


def test_compare_page_views_by_page_match_page_views(tools, api):
    rows = {
        r["group"]: r for r in tools.compare("page_views", "page", WEEK, PREV_WEEK, 100)["rows"]
    }
    for side, period in (("base", WEEK), ("compare", PREV_WEEK)):
        dash = api("/api/engagement/page-views", **_params(*period, limit=1000))
        assert dash
        for r in dash:
            assert rows[r["page"]][side] == r["totalViews"], (side, r["page"])


def test_compare_campaign_sessions_match_campaigns(tools, api):
    rows = {
        r["group"]: r for r in tools.compare("sessions", "campaign", WEEK, PREV_WEEK, 100)["rows"]
    }
    for side, period in (("base", WEEK), ("compare", PREV_WEEK)):
        for r in api("/api/acquisition/campaigns", **_params(*period)):
            assert rows[r["campaign"]][side] == r["sessions"], (side, r["campaign"])


# ---------------------------------------------------------------------------
# get_kpi_report
# ---------------------------------------------------------------------------


def test_kpi_report_matches_dashboard_report(tools, api):
    report = build_kpi_report(tools, START, END)
    dash = api("/api/report/kpi-report", **_params(START, END))
    assert report["overview"]["sessions"] == sum(r["sessions"] for r in dash["visitors"]["data"])
    assert report["overview"]["daily_visitors_sum"] == sum(
        r["visitors"] for r in dash["visitors"]["data"]
    )
    assert report["overview"]["conversions"] == sum(
        r["conversions"] for r in dash["conversions"]["data"]
    )
    assert report["overview"] == tools.overview(START, END)


# ---------------------------------------------------------------------------
# MCP 호출 경로 전체 (실제 DB, 대시보드 없이도 실행)
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp_client(db_executor):
    app.dependency_overrides[get_settings] = lambda: Settings(
        jwt_secret=SECRET, cors_allowed_origins="http://localhost:3000"
    )
    with TestClient(app) as client:
        app.state.executor = db_executor
        yield client
        app.state.executor = None  # 모듈 픽스처가 닫는다
    app.dependency_overrides.clear()


def test_all_tools_work_through_mcp_with_real_db(mcp_client):
    base = {"start_date": START.isoformat(), "end_date": END.isoformat()}
    headers = _auth(sdk_key=DEMO_KEY)
    calls = {
        "get_overview": base,
        "get_page_stats": {**base, "sort_by": "exit_rate", "limit": 5},
        "get_traffic_sources": {**base, "group_by": "medium", "limit": 5},
        "get_funnel_conversion": {**base, "steps": ["/cart", "/checkout", "/checkout/success"]},
        "get_dropoff_summary": {**base, "limit": 5},
        "compare_periods": {
            "metric": "conversion_rate",
            "group_by": "channel",
            "limit": 5,
            "start_date": WEEK[0].isoformat(),
            "end_date": WEEK[1].isoformat(),
            "compare_start_date": PREV_WEEK[0].isoformat(),
            "compare_end_date": PREV_WEEK[1].isoformat(),
        },
        "get_kpi_report": base,
    }
    for name, args in calls.items():
        result = call(mcp_client, name, args, headers=headers)
        assert not result.get("isError"), (name, result)
        assert result["content"][0]["text"] and result["structuredContent"], name
    other = call(mcp_client, "get_overview", base, headers=_auth(sdk_key="other-tenant"))
    assert other["structuredContent"]["sessions"] == 0  # RLS: 다른 테넌트는 데이터가 없다


@pytest.mark.parametrize(
    "metric",
    [
        "visitors",
        "sessions",
        "page_views",
        "bounce_rate",
        "engagement_rate",
        "conversion_rate",
        "conversions",
        "revenue",
        "exit_rate",
        "avg_time_on_page",
        "avg_session_duration",
    ],
)
def test_every_compare_metric_runs_on_db(tools, metric):
    from app.mcp.tools.metric_sql import COMPARE_METRICS

    for group_by in ["none", *COMPARE_METRICS[metric].groups]:
        data = tools.compare(metric, group_by, WEEK, PREV_WEEK, 5)
        assert data["rows"], (metric, group_by)
        assert data["rows"][0]["base"] is not None, (metric, group_by)
