"""정형 지표 tool 의 SQL 템플릿과 화이트리스트.

* 사용자 입력(날짜, 페이지 경로, limit)은 모두 %(name)s 바인드 파라미터로만 넘긴다.
  SQL 문자열에 끼워 넣는 것은 이 파일의 상수(컬럼식, 정렬 키)뿐이다.
* sdk_key 조건은 쓰지 않는다. 읽기 전용 롤의 RLS 가 테넌트 행만 보이게 한다.
* 비율은 SQL 이 아니라 호출 측(metrics.py)에서 합계로 계산한다. 정렬에만 SQL 식을 쓴다.
* 계산식 출처
  - 지표 정의: agent/app/knowledge/catalog/metrics.yaml
  - 대시보드 집계식: backend OverviewController, EngagementController, AcquisitionController,
    FunnelController, StatsController
"""

from dataclasses import dataclass
from typing import Final

# ---------------------------------------------------------------------------
# get_overview
# 출처: metrics.yaml unique_visitors(agg_daily_users), sessions·bounce_rate·engagement_rate·
#       conversion_rate·revenue(agg_traffic_hourly), avg_session_duration(agg_user_session_daily),
#       new_returning_visitors(daily_metrics)
#       대시보드: OverviewController.userStats (visitor_days, 평균 세션 시간),
#       AcquisitionController.funnelConversion (funnel_* 합)
# ---------------------------------------------------------------------------
OVERVIEW: Final = """
WITH u AS (
    SELECT count(DISTINCT client_id) AS unique_visitors
    FROM agg_daily_users
    WHERE summary_date BETWEEN %(start)s AND %(end)s
), s AS (
    SELECT COALESCE(sum(users), 0) AS visitor_days,
           COALESCE(sum(sessions), 0) AS user_sessions,
           COALESCE(sum(session_duration_sum), 0) AS session_duration_sum
    FROM agg_user_session_daily
    WHERE summary_date BETWEEN %(start)s AND %(end)s
), t AS (
    SELECT COALESCE(sum(sessions), 0) AS sessions,
           COALESCE(sum(bounced_sessions), 0) AS bounced_sessions,
           COALESCE(sum(conversions), 0) AS conversions,
           COALESCE(sum(conversion_value_sum), 0) AS revenue,
           COALESCE(sum(funnel_visits), 0) AS funnel_visits,
           COALESCE(sum(funnel_engaged), 0) AS funnel_engaged,
           COALESCE(sum(funnel_converted), 0) AS funnel_converted,
           max(summary_date) AS data_through
    FROM agg_traffic_hourly
    WHERE summary_date BETWEEN %(start)s AND %(end)s
), m AS (
    SELECT count(*) AS metric_days,
           COALESCE(sum(new_visitors), 0) AS new_visitors,
           COALESCE(sum(existing_visitors), 0) AS existing_visitors
    FROM daily_metrics
    WHERE date BETWEEN %(start)s AND %(end)s
)
SELECT u.unique_visitors, s.visitor_days, s.user_sessions, s.session_duration_sum,
       t.sessions, t.bounced_sessions, t.conversions, t.revenue,
       t.funnel_visits, t.funnel_engaged, t.funnel_converted, t.data_through,
       m.metric_days, m.new_visitors, m.existing_visitors
FROM u, s, t, m
"""

# ---------------------------------------------------------------------------
# get_page_stats
# 출처: metrics.yaml page_views·exit_rate·avg_time_on_page(agg_page_daily),
#       bounce_rate(agg_traffic_hourly 의 랜딩 페이지 기준)
#       대시보드: EngagementController.pageViews / exitRates / pageTimes,
#       AcquisitionController.landingPages (랜딩 페이지 '' 는 '/' 로 본다)
# ---------------------------------------------------------------------------
# sort_by → ORDER BY 식. 사용자 입력은 이 키로만 고른다
PAGE_SORT: Final[dict[str, str]] = {
    "views": "p.page_views",
    "bounce_rate": "l.bounced_sessions * 100.0 / NULLIF(l.landing_sessions, 0)",
    "exit_rate": "p.exits * 100.0 / p.page_views",
    "avg_time": "p.time_on_page_sum / p.page_views",
}

_PAGE_STATS: Final = """
WITH p AS (
    SELECT page_path,
           sum(page_views) AS page_views,
           sum(sessions) AS sessions,
           sum(exits) AS exits,
           COALESCE(sum(time_on_page_sum), 0) AS time_on_page_sum
    FROM agg_page_daily
    WHERE summary_date BETWEEN %(start)s AND %(end)s
    GROUP BY page_path
    HAVING sum(page_views) > 0
), l AS (
    SELECT COALESCE(NULLIF(landing_page, ''), '/') AS page_path,
           sum(sessions) AS landing_sessions,
           sum(bounced_sessions) AS bounced_sessions
    FROM agg_traffic_hourly
    WHERE summary_date BETWEEN %(start)s AND %(end)s
    GROUP BY 1
)
SELECT p.page_path, p.page_views, p.sessions, p.exits, p.time_on_page_sum,
       l.landing_sessions, l.bounced_sessions
FROM p LEFT JOIN l ON l.page_path = p.page_path
ORDER BY {order} DESC NULLS LAST, p.page_views DESC, p.page_path
LIMIT %(limit)s
"""


def page_stats_sql(sort_by: str) -> str:
    return _PAGE_STATS.format(order=PAGE_SORT[sort_by])


# ---------------------------------------------------------------------------
# get_traffic_sources
# 출처: metrics.yaml sessions·bounce_rate·engagement_rate·conversion_rate·revenue
#       (agg_traffic_hourly)
#       대시보드: AcquisitionController.topChannels / campaigns (빈 소스는 direct, 빈 캠페인은 none)
# agg_traffic_hourly 에는 국가 컬럼이 없어 country 대신 medium 을 쓴다
# ---------------------------------------------------------------------------
TRAFFIC_GROUP: Final[dict[str, str]] = {
    "channel": "COALESCE(NULLIF(traffic_source, ''), 'direct')",
    "medium": "COALESCE(NULLIF(traffic_medium, ''), 'none')",
    "campaign": "COALESCE(NULLIF(traffic_campaign, ''), 'none')",
}

_TRAFFIC_SOURCES: Final = """
SELECT {group_expr} AS grp,
       sum(users) AS users,
       sum(sessions) AS sessions,
       sum(bounced_sessions) AS bounced_sessions,
       sum(conversions) AS conversions,
       COALESCE(sum(conversion_value_sum), 0) AS revenue,
       sum(funnel_visits) AS funnel_visits,
       sum(funnel_engaged) AS funnel_engaged,
       sum(funnel_converted) AS funnel_converted,
       sum(sum(sessions)) OVER () AS total_sessions
FROM agg_traffic_hourly
WHERE summary_date BETWEEN %(start)s AND %(end)s
GROUP BY 1
ORDER BY sessions DESC, grp
LIMIT %(limit)s
"""


def traffic_sources_sql(group_by: str) -> str:
    return _TRAFFIC_SOURCES.format(group_expr=TRAFFIC_GROUP[group_by])


# ---------------------------------------------------------------------------
# get_funnel_conversion
# 출처: metrics.yaml page_transition_rate (agg_funnel_links_daily 이동 세션 /
#       agg_page_daily 시작 페이지 세션), 대시보드: FunnelController.nextSteps
#       conversion_events: 활성 전환 이벤트(is_active = 1)와 기간 발생 수(agg_event_daily)
# ---------------------------------------------------------------------------
FUNNEL_TRANSITIONS: Final = """
SELECT t.ord, t.source, t.target, COALESCE(sum(l.sessions), 0) AS sessions
FROM unnest(%(sources)s::text[], %(targets)s::text[]) WITH ORDINALITY AS t(source, target, ord)
LEFT JOIN agg_funnel_links_daily l
       ON l.source = t.source AND l.target = t.target
      AND l.summary_date BETWEEN %(start)s AND %(end)s
GROUP BY t.ord, t.source, t.target
ORDER BY t.ord
"""

FUNNEL_PAGE_SESSIONS: Final = """
SELECT page_path, sum(sessions) AS sessions, sum(page_views) AS page_views
FROM agg_page_daily
WHERE page_path = ANY(%(steps)s::text[]) AND summary_date BETWEEN %(start)s AND %(end)s
GROUP BY page_path
"""

FUNNEL_CONVERSION_EVENTS: Final = """
SELECT ce.event_name, COALESCE(sum(e.event_count), 0) AS event_count
FROM conversion_events ce
LEFT JOIN agg_event_daily e
       ON e.event_name = ce.event_name AND e.summary_date BETWEEN %(start)s AND %(end)s
WHERE ce.is_active = 1
GROUP BY ce.event_name
ORDER BY ce.event_name
"""

# ---------------------------------------------------------------------------
# get_dropoff_summary
# 출처: 대시보드 StatsController.dropoffSummary / EngagementController.exitRates
#       (exits / page_views), metrics.yaml exit_rate. 세션 마지막 페이지는 agg_sankey_paths_daily
# ---------------------------------------------------------------------------
DROPOFF_EXIT_PAGES: Final = """
SELECT page_path, sum(page_views) AS page_views, sum(exits) AS exits
FROM agg_page_daily
WHERE summary_date BETWEEN %(start)s AND %(end)s
GROUP BY page_path
HAVING sum(page_views) > 0
ORDER BY sum(exits) * 100.0 / sum(page_views) DESC, sum(page_views) DESC, page_path
LIMIT %(limit)s
"""

DROPOFF_ENDING_PAGES: Final = """
WITH ends AS (
    SELECT url_path[cardinality(url_path)] AS page_path
    FROM agg_sankey_paths_daily
    WHERE summary_date BETWEEN %(start)s AND %(end)s AND cardinality(url_path) > 0
)
SELECT page_path, count(*) AS sessions, sum(count(*)) OVER () AS total_sessions
FROM ends
GROUP BY page_path
ORDER BY sessions DESC, page_path
LIMIT %(limit)s
"""

# ---------------------------------------------------------------------------
# compare_periods
# 지표는 (합계 컴포넌트, 계산식) 으로 정의하고, 두 기간을 FILTER 로 한 번에 센다.
# 출처는 지표마다 metrics.yaml 의 이름을 적는다
# ---------------------------------------------------------------------------
_TRAFFIC_GROUPS: Final = dict(TRAFFIC_GROUP)
_LANDING: Final = {**_TRAFFIC_GROUPS, "page": "COALESCE(NULLIF(landing_page, ''), '/')"}


@dataclass(frozen=True)
class CompareMetric:
    table: str
    date_column: str
    # 컴포넌트 이름 → 집계식. {f} 자리에 기간 FILTER 조건이 들어간다
    components: dict[str, str]
    # (분자, 분모, 배율). 분모가 없으면 분자 그대로 쓴다
    numerator: str
    denominator: str | None
    scale: float
    unit: str
    weight: str  # 그룹 정렬에 쓰는 컴포넌트
    groups: dict[str, str]  # group_by → 컬럼식 (none 은 항상 가능)
    source: str  # metrics.yaml 지표 이름


def _sum(column: str) -> str:
    return f"COALESCE(sum({column}) FILTER ({{f}}), 0)"


COMPARE_METRICS: Final[dict[str, CompareMetric]] = {
    # metrics.yaml unique_visitors: 기간 안 count(DISTINCT client_id). 그룹 불가
    "visitors": CompareMetric(
        "agg_daily_users",
        "summary_date",
        {"n": "count(DISTINCT client_id) FILTER ({f})"},
        "n",
        None,
        1,
        "명",
        "n",
        {},
        "unique_visitors",
    ),
    # metrics.yaml sessions
    "sessions": CompareMetric(
        "agg_traffic_hourly",
        "summary_date",
        {"n": _sum("sessions")},
        "n",
        None,
        1,
        "세션",
        "n",
        _TRAFFIC_GROUPS,
        "sessions",
    ),
    # metrics.yaml page_views
    "page_views": CompareMetric(
        "agg_page_daily",
        "summary_date",
        {"n": _sum("page_views")},
        "n",
        None,
        1,
        "회",
        "n",
        {"page": "page_path"},
        "page_views",
    ),
    # metrics.yaml bounce_rate. page 는 랜딩 페이지 기준
    "bounce_rate": CompareMetric(
        "agg_traffic_hourly",
        "summary_date",
        {"n": _sum("bounced_sessions"), "d": _sum("sessions")},
        "n",
        "d",
        100,
        "%",
        "d",
        _LANDING,
        "bounce_rate",
    ),
    # metrics.yaml engagement_rate (방문자 기준 참여 비율)
    "engagement_rate": CompareMetric(
        "agg_traffic_hourly",
        "summary_date",
        {"n": _sum("funnel_engaged"), "d": _sum("funnel_visits")},
        "n",
        "d",
        100,
        "%",
        "d",
        _TRAFFIC_GROUPS,
        "engagement_rate",
    ),
    # metrics.yaml conversion_rate (전환 건수 / 세션)
    "conversion_rate": CompareMetric(
        "agg_traffic_hourly",
        "summary_date",
        {"n": _sum("conversions"), "d": _sum("sessions")},
        "n",
        "d",
        100,
        "%",
        "d",
        _TRAFFIC_GROUPS,
        "conversion_rate",
    ),
    # metrics.yaml conversions
    "conversions": CompareMetric(
        "agg_traffic_hourly",
        "summary_date",
        {"n": _sum("conversions")},
        "n",
        None,
        1,
        "건",
        "n",
        _TRAFFIC_GROUPS,
        "conversions",
    ),
    # metrics.yaml revenue
    "revenue": CompareMetric(
        "agg_traffic_hourly",
        "summary_date",
        {"n": _sum("conversion_value_sum")},
        "n",
        None,
        1,
        "원",
        "n",
        _TRAFFIC_GROUPS,
        "revenue",
    ),
    # metrics.yaml exit_rate
    "exit_rate": CompareMetric(
        "agg_page_daily",
        "summary_date",
        {"n": _sum("exits"), "d": _sum("page_views")},
        "n",
        "d",
        100,
        "%",
        "d",
        {"page": "page_path"},
        "exit_rate",
    ),
    # metrics.yaml avg_time_on_page
    "avg_time_on_page": CompareMetric(
        "agg_page_daily",
        "summary_date",
        {"n": _sum("time_on_page_sum"), "d": _sum("page_views")},
        "n",
        "d",
        1,
        "초",
        "d",
        {"page": "page_path"},
        "avg_time_on_page",
    ),
    # metrics.yaml avg_session_duration
    "avg_session_duration": CompareMetric(
        "agg_user_session_daily",
        "summary_date",
        {"n": _sum("session_duration_sum"), "d": _sum("sessions")},
        "n",
        "d",
        1,
        "초",
        "d",
        {},
        "avg_session_duration",
    ),
}


def compare_sql(metric: CompareMetric, group_by: str) -> str:
    """두 기간(base_*, cmp_*)을 한 번에 센다. 그룹 식과 컬럼은 이 파일의 상수에서만 온다."""
    base = f"{metric.date_column} BETWEEN %(base_start)s AND %(base_end)s"
    cmp_ = f"{metric.date_column} BETWEEN %(cmp_start)s AND %(cmp_end)s"
    select: list[str] = []
    for name, template in metric.components.items():
        select.append(template.format(f=f"WHERE {base}") + f" AS {name}_base")
        select.append(template.format(f=f"WHERE {cmp_}") + f" AS {name}_cmp")
    where = f"WHERE ({base}) OR ({cmp_})"
    columns = ", ".join(select)
    if group_by == "none":
        return f"SELECT NULL::text AS grp, {columns} FROM {metric.table} {where}"
    w = metric.weight
    inner = (
        f"SELECT {metric.groups[group_by]} AS grp, {columns} FROM {metric.table} {where} GROUP BY 1"
    )
    return f"SELECT * FROM ({inner}) g ORDER BY {w}_base + {w}_cmp DESC, grp LIMIT %(limit)s"
