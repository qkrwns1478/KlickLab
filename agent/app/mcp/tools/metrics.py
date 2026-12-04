"""정형 지표 tool 7개: 자주 묻는 지표를 SQL 생성 없이 조회한다.

* SQL 템플릿과 화이트리스트는 metric_sql.py. 사용자 입력은 전부 바인드 파라미터로 넘긴다.
* sdk_key 는 인자로 받지 않고 인증 미들웨어가 넣은 사용자에서만 꺼낸다.
* 결과는 요약 텍스트(content)와 구조화 데이터(structuredContent)를 함께 돌려준다.
* 비율(%)은 합계로 다시 계산해 소수 셋째 자리까지 반올림한다.
"""

import asyncio
import re
from collections.abc import Callable
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from app.api.ask import shared_executor
from app.config import Settings
from app.mcp.auth import current_mcp_user
from app.mcp.tools import metric_sql as q
from app.sql.executor import SQLExecutionError, SQLExecutor

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)

MAX_DAYS = 366
DEFAULT_LIMIT = 10
MAX_LIMIT = 100
MIN_STEPS, MAX_STEPS = 2, 10
MAX_PATH_LENGTH = 200
DEFAULT_FUNNEL_STEPS = ["/cart", "/checkout", "/checkout/success"]  # KPI 리포트 기본 퍼널
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SortBy = Literal["views", "bounce_rate", "exit_rate", "avg_time"]
TrafficGroup = Literal["channel", "medium", "campaign"]
CompareMetricName = Literal[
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
]
CompareGroup = Literal["none", "channel", "medium", "campaign", "page"]

_FRESHNESS = (
    "집계 테이블은 배치로 갱신되어 최근 날짜(오늘·어제)는 늦게 반영될 수 있다. "
    "날짜는 YYYY-MM-DD(Asia/Seoul, 양 끝 포함, 최대 366일)."
)

# ---------------------------------------------------------------------------
# 입력 검증
# ---------------------------------------------------------------------------


def parse_date(name: str, value: str) -> date:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ToolError(f"{name} 은(는) YYYY-MM-DD 형식이어야 한다: {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{name} 에 존재하지 않는 날짜다: {value}") from None


def parse_range(start: str, end: str, *, prefix: str = "") -> tuple[date, date]:
    s = parse_date(f"{prefix}start_date", start)
    e = parse_date(f"{prefix}end_date", end)
    if s > e:
        raise ToolError(f"{prefix}start_date({start}) 가 {prefix}end_date({end}) 보다 늦다.")
    days = (e - s).days + 1
    if days > MAX_DAYS:
        raise ToolError(f"기간은 최대 {MAX_DAYS}일이다. 요청한 기간은 {days}일이다.")
    return s, e


def check_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ToolError(f"limit 은 1~{MAX_LIMIT} 사이의 정수여야 한다: {limit!r}")
    return limit


def check_steps(steps: list[str]) -> list[str]:
    if not MIN_STEPS <= len(steps) <= MAX_STEPS:
        raise ToolError(f"steps 는 {MIN_STEPS}~{MAX_STEPS}개여야 한다. 받은 개수: {len(steps)}")
    for step in steps:
        if not isinstance(step, str) or not step.startswith("/") or len(step) > MAX_PATH_LENGTH:
            raise ToolError(
                f"steps 의 각 항목은 /로 시작하는 페이지 경로(최대 {MAX_PATH_LENGTH}자)여야 한다: "
                f"{step!r}"
            )
    return steps


# ---------------------------------------------------------------------------
# 숫자 처리
# ---------------------------------------------------------------------------


def _pct(num: float | None, den: float | None) -> float | None:
    if not den:
        return None
    return round((num or 0) * 100 / den, 3)


def _ratio(num: float | None, den: float | None) -> float | None:
    if not den:
        return None
    return round((num or 0) / den, 3)


def _num(value: Any) -> int | float:
    if value is None:
        return 0
    return value


def _fmt(value: Any, unit: str = "") -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        text = f"{value:,.3f}".rstrip("0").rstrip(".")
    else:
        text = f"{value:,}"
    return f"{text}{unit}"


def _change_text(current: Any, previous: Any, *, is_rate: bool) -> str:
    if current is None or previous is None:
        return "-"
    diff = current - previous
    if is_rate:
        return f"{diff:+.1f}%p"
    if not previous:
        return "-"
    return f"{diff / previous * 100:+.1f}%"


def _period(start: date, end: date) -> dict[str, Any]:
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "days": (end - start).days + 1,
    }


def _period_text(start: date, end: date) -> str:
    return f"{start.isoformat()} ~ {end.isoformat()} ({(end - start).days + 1}일)"


def _rows(result: Any) -> list[dict[str, Any]]:
    return [dict(zip(result.columns, row, strict=True)) for row in result.rows]


def _result(summary: str, data: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=summary)], structured_content=data)


# ---------------------------------------------------------------------------
# 조회 (동기. 호출 측에서 스레드로 실행한다)
# ---------------------------------------------------------------------------


class MetricQueries:
    def __init__(self, executor: SQLExecutor, sdk_key: str):
        self._executor = executor
        self._sdk_key = sdk_key

    def _query(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            return _rows(self._executor.execute(sql, self._sdk_key, params=params))
        except SQLExecutionError as e:
            raise ToolError(e.message) from None

    # -- get_overview -------------------------------------------------------
    def overview(self, start: date, end: date) -> dict[str, Any]:
        row = self._query(q.OVERVIEW, {"start": start, "end": end})[0]
        sessions = _num(row["sessions"])
        user_sessions = _num(row["user_sessions"])
        new_v, old_v = _num(row["new_visitors"]), _num(row["existing_visitors"])
        data: dict[str, Any] = {
            "period": _period(start, end),
            "unique_visitors": _num(row["unique_visitors"]),
            "daily_visitors_sum": _num(row["visitor_days"]),
            "sessions": sessions,
            "avg_session_seconds": _ratio(_num(row["session_duration_sum"]), user_sessions),
            "bounce_rate": _pct(_num(row["bounced_sessions"]), sessions),
            "engagement_rate": _pct(_num(row["funnel_engaged"]), _num(row["funnel_visits"])),
            "conversions": _num(row["conversions"]),
            "conversion_rate": _pct(_num(row["conversions"]), sessions),
            "visitor_conversion_rate": _pct(
                _num(row["funnel_converted"]), _num(row["funnel_visits"])
            ),
            "revenue": _num(row["revenue"]),
            "new_visitors": new_v,
            "returning_visitors": old_v,
            "new_visitor_rate": _pct(new_v, new_v + old_v),
            "new_returning_days": _num(row["metric_days"]),
            "data_through": row["data_through"],
        }
        return data

    # -- get_page_stats -----------------------------------------------------
    def page_stats(self, start: date, end: date, sort_by: str, limit: int) -> dict[str, Any]:
        rows = self._query(q.page_stats_sql(sort_by), {"start": start, "end": end, "limit": limit})
        pages = []
        for r in rows:
            views = _num(r["page_views"])
            landing = r["landing_sessions"]
            pages.append(
                {
                    "page_path": r["page_path"],
                    "page_views": views,
                    "sessions": _num(r["sessions"]),
                    "exits": _num(r["exits"]),
                    "exit_rate": _pct(_num(r["exits"]), views),
                    "avg_time_on_page": _ratio(_num(r["time_on_page_sum"]), views),
                    "landing_sessions": _num(landing),
                    "bounce_rate": _pct(_num(r["bounced_sessions"]), landing),
                }
            )
        return {"period": _period(start, end), "sort_by": sort_by, "limit": limit, "pages": pages}

    # -- get_traffic_sources -----------------------------------------------
    def traffic_sources(self, start: date, end: date, group_by: str, limit: int) -> dict[str, Any]:
        rows = self._query(
            q.traffic_sources_sql(group_by), {"start": start, "end": end, "limit": limit}
        )
        total = _num(rows[0]["total_sessions"]) if rows else 0
        sources = []
        for r in rows:
            sessions = _num(r["sessions"])
            sources.append(
                {
                    "group": r["grp"],
                    "sessions": sessions,
                    "session_share": _pct(sessions, total),
                    "users": _num(r["users"]),
                    "bounce_rate": _pct(_num(r["bounced_sessions"]), sessions),
                    "engagement_rate": _pct(_num(r["funnel_engaged"]), _num(r["funnel_visits"])),
                    "conversions": _num(r["conversions"]),
                    "conversion_rate": _pct(_num(r["conversions"]), sessions),
                    "revenue": _num(r["revenue"]),
                }
            )
        return {
            "period": _period(start, end),
            "group_by": group_by,
            "total_sessions": total,
            "sources": sources,
        }

    # -- get_funnel_conversion ---------------------------------------------
    def funnel(self, start: date, end: date, steps: list[str]) -> dict[str, Any]:
        base = {"start": start, "end": end}
        links = self._query(
            q.FUNNEL_TRANSITIONS,
            {**base, "sources": steps[:-1], "targets": steps[1:]},
        )
        pages = {
            r["page_path"]: r for r in self._query(q.FUNNEL_PAGE_SESSIONS, {**base, "steps": steps})
        }
        events = self._query(q.FUNNEL_CONVERSION_EVENTS, base)
        out_steps = []
        for i, path in enumerate(steps):
            page_sessions = _num(pages.get(path, {}).get("sessions"))
            step: dict[str, Any] = {
                "step": i + 1,
                "page_path": path,
                "sessions": page_sessions,
                "next_page": None,
                "transition_sessions": None,
                "transition_rate": None,
            }
            if i < len(links):
                moved = _num(links[i]["sessions"])
                step.update(
                    next_page=steps[i + 1],
                    transition_sessions=moved,
                    transition_rate=_pct(moved, page_sessions),
                )
            out_steps.append(step)
        return {
            "period": _period(start, end),
            "steps": out_steps,
            "active_conversion_events": [
                {"event_name": r["event_name"], "event_count": _num(r["event_count"])}
                for r in events
            ],
        }

    # -- get_dropoff_summary -----------------------------------------------
    def dropoff(self, start: date, end: date, limit: int) -> dict[str, Any]:
        params = {"start": start, "end": end, "limit": limit}
        exits = self._query(q.DROPOFF_EXIT_PAGES, params)
        ends = self._query(q.DROPOFF_ENDING_PAGES, params)
        total = _num(ends[0]["total_sessions"]) if ends else 0
        return {
            "period": _period(start, end),
            "exit_pages": [
                {
                    "page_path": r["page_path"],
                    "page_views": _num(r["page_views"]),
                    "exits": _num(r["exits"]),
                    "exit_rate": _pct(_num(r["exits"]), _num(r["page_views"])),
                }
                for r in exits
            ],
            "ending_pages": [
                {
                    "page_path": r["page_path"],
                    "sessions": _num(r["sessions"]),
                    "session_share": _pct(_num(r["sessions"]), total),
                }
                for r in ends
            ],
            "sessions_with_path": total,
        }

    # -- compare_periods ---------------------------------------------------
    def compare(
        self,
        metric: str,
        group_by: str,
        base: tuple[date, date],
        other: tuple[date, date],
        limit: int,
    ) -> dict[str, Any]:
        spec = q.COMPARE_METRICS[metric]
        params = {
            "base_start": base[0],
            "base_end": base[1],
            "cmp_start": other[0],
            "cmp_end": other[1],
            "limit": limit,
        }
        if group_by == "none":
            params.pop("limit")
        rows = self._query(q.compare_sql(spec, group_by), params)

        def value(r: dict[str, Any], side: str) -> int | float | None:
            n = _num(r[f"{spec.numerator}_{side}"])
            if spec.denominator is None:
                return n
            d = _num(r[f"{spec.denominator}_{side}"])
            return round(n * spec.scale / d, 3) if d else None

        out = []
        for r in rows:
            b, c = value(r, "base"), value(r, "cmp")
            diff = round(b - c, 3) if b is not None and c is not None else None
            out.append(
                {
                    "group": r["grp"],
                    "base": b,
                    "compare": c,
                    "change": diff,
                    "change_pct": round(diff * 100 / c, 3) if diff is not None and c else None,
                }
            )
        return {
            "metric": metric,
            "group_by": group_by,
            "unit": spec.unit,
            "base_period": _period(*base),
            "compare_period": _period(*other),
            "rows": out,
        }


# ---------------------------------------------------------------------------
# 요약 텍스트
# ---------------------------------------------------------------------------


def _no_data(data: dict[str, Any]) -> bool:
    return not data["sessions"] and not data["unique_visitors"]


def summarize_overview(d: dict[str, Any]) -> str:
    p = d["period"]
    head = f"기간 {p['start_date']} ~ {p['end_date']} ({p['days']}일)"
    if _no_data(d):
        return f"{head}: 조회된 데이터가 없다. 기간을 확인하거나 배치 반영을 기다려라."
    lines = [
        f"{head} 요약",
        f"- 순 방문자 {_fmt(d['unique_visitors'], '명')} "
        f"(일별 방문자 합 {_fmt(d['daily_visitors_sum'], '명')}), 세션 {_fmt(d['sessions'], '건')}",
        f"- 평균 세션 시간 {_fmt(d['avg_session_seconds'], '초')}, "
        f"이탈률 {_fmt(d['bounce_rate'], '%')}, 참여율 {_fmt(d['engagement_rate'], '%')}",
        f"- 전환 {_fmt(d['conversions'], '건')} (세션 대비 {_fmt(d['conversion_rate'], '%')}, "
        f"방문자 대비 {_fmt(d['visitor_conversion_rate'], '%')}), 매출 {_fmt(d['revenue'], '원')}",
    ]
    if d["new_returning_days"]:
        lines.append(
            f"- 신규 {_fmt(d['new_visitors'])} / 재방문 {_fmt(d['returning_visitors'])} "
            f"(daily_metrics {d['new_returning_days']}일치 기준)"
        )
    else:
        lines.append("- 신규/재방문: 이 기간의 daily_metrics 집계가 아직 없다.")
    if d["data_through"]:
        lines.append(f"- 집계 반영 기준일: {d['data_through']}")
    return "\n".join(lines)


def summarize_pages(d: dict[str, Any]) -> str:
    p = d["period"]
    head = f"기간 {p['start_date']} ~ {p['end_date']}, 정렬 {d['sort_by']}"
    if not d["pages"]:
        return f"{head}: 조회된 페이지가 없다."
    lines = [f"{head}: 상위 {len(d['pages'])}개 페이지"]
    for r in d["pages"][:5]:
        lines.append(
            f"- {r['page_path']}: 페이지뷰 {_fmt(r['page_views'])}, "
            f"종료율 {_fmt(r['exit_rate'], '%')}, "
            f"평균 체류 {_fmt(r['avg_time_on_page'], '초')}, 이탈률 {_fmt(r['bounce_rate'], '%')}"
        )
    if len(d["pages"]) > 5:
        lines.append(f"- 이하 {len(d['pages']) - 5}개는 structuredContent 에 있다.")
    return "\n".join(lines)


def summarize_traffic(d: dict[str, Any]) -> str:
    p = d["period"]
    head = (
        f"기간 {p['start_date']} ~ {p['end_date']}, "
        f"{d['group_by']}별 세션 {_fmt(d['total_sessions'])}건"
    )
    if not d["sources"]:
        return f"{head}: 조회된 데이터가 없다."
    lines = [head]
    for r in d["sources"][:5]:
        lines.append(
            f"- {r['group']}: 세션 {_fmt(r['sessions'])} ({_fmt(r['session_share'], '%')}), "
            f"이탈률 {_fmt(r['bounce_rate'], '%')}, 전환율 {_fmt(r['conversion_rate'], '%')}"
        )
    if len(d["sources"]) > 5:
        lines.append(f"- 이하 {len(d['sources']) - 5}개는 structuredContent 에 있다.")
    return "\n".join(lines)


def summarize_funnel(d: dict[str, Any]) -> str:
    p = d["period"]
    lines = [f"기간 {p['start_date']} ~ {p['end_date']} 퍼널 (인접 단계로 직접 이동한 세션 기준)"]
    for s in d["steps"]:
        text = f"- {s['step']}. {s['page_path']}: 세션 {_fmt(s['sessions'])}"
        if s["next_page"] is not None:
            text += (
                f" -> {s['next_page']} 이동 {_fmt(s['transition_sessions'])} "
                f"({_fmt(s['transition_rate'], '%')})"
            )
        lines.append(text)
    if d["active_conversion_events"]:
        events = ", ".join(
            f"{e['event_name']} {_fmt(e['event_count'])}건" for e in d["active_conversion_events"]
        )
        lines.append(f"- 활성 전환 이벤트: {events}")
    return "\n".join(lines)


def summarize_dropoff(d: dict[str, Any]) -> str:
    p = d["period"]
    head = f"기간 {p['start_date']} ~ {p['end_date']} 이탈 요약"
    if not d["exit_pages"] and not d["ending_pages"]:
        return f"{head}: 조회된 데이터가 없다."
    lines = [head, "종료율이 높은 페이지"]
    for r in d["exit_pages"][:5]:
        lines.append(
            f"- {r['page_path']}: 종료율 {_fmt(r['exit_rate'], '%')} "
            f"(페이지뷰 {_fmt(r['page_views'])}, 종료 {_fmt(r['exits'])})"
        )
    lines.append(
        f"세션이 가장 많이 끝난 페이지 (경로가 있는 세션 {_fmt(d['sessions_with_path'])}건)"
    )
    for r in d["ending_pages"][:5]:
        lines.append(
            f"- {r['page_path']}: {_fmt(r['sessions'])}세션 ({_fmt(r['session_share'], '%')})"
        )
    return "\n".join(lines)


def summarize_compare(d: dict[str, Any]) -> str:
    b, c = d["base_period"], d["compare_period"]
    head = (
        f"{d['metric']} ({d['unit']}) 기준 {b['start_date']}~{b['end_date']} vs "
        f"비교 {c['start_date']}~{c['end_date']}"
    )
    if not d["rows"]:
        return f"{head}: 조회된 데이터가 없다."
    is_rate = d["unit"] == "%"
    lines = [head]
    for r in d["rows"][:10]:
        label = r["group"] if r["group"] is not None else "전체"
        lines.append(
            f"- {label}: {_fmt(r['base'])} vs {_fmt(r['compare'])} "
            f"(변화 {_fmt(r['change'])}"
            f"{'%p' if is_rate else ''}, {_fmt(r['change_pct'], '%')})"
        )
    if len(d["rows"]) > 10:
        lines.append(f"- 이하 {len(d['rows']) - 10}개는 structuredContent 에 있다.")
    return "\n".join(lines)


def _md_row(cells: list[Any]) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


def render_kpi_markdown(report: dict[str, Any]) -> str:
    cur, prev = report["overview"], report["previous_overview"]
    p, pp = report["period"], report["previous_period"]
    lines = [
        "# KlickLab KPI 리포트",
        "",
        f"- 기간: {p['start_date']} ~ {p['end_date']} ({p['days']}일)",
        f"- 비교 기간: {pp['start_date']} ~ {pp['end_date']} ({pp['days']}일)",
    ]
    if cur["data_through"]:
        lines.append(
            f"- 집계 반영 기준일: {cur['data_through']} (배치 집계라 최근 날짜는 늦게 반영된다)"
        )
    lines += [
        "",
        "## 핵심 지표",
        "",
        _md_row(["지표", "값", "비교 기간", "변화"]),
        _md_row(["---"] * 4),
    ]
    metrics: list[tuple[str, str, str, bool]] = [
        ("순 방문자", "unique_visitors", "명", False),
        ("세션", "sessions", "건", False),
        ("평균 세션 시간", "avg_session_seconds", "초", False),
        ("이탈률", "bounce_rate", "%", True),
        ("참여율", "engagement_rate", "%", True),
        ("전환", "conversions", "건", False),
        ("전환율(세션 대비)", "conversion_rate", "%", True),
        ("매출", "revenue", "원", False),
    ]
    for label, key, unit, is_rate in metrics:
        lines.append(
            _md_row(
                [
                    label,
                    _fmt(cur[key], unit),
                    _fmt(prev[key], unit),
                    _change_text(cur[key], prev[key], is_rate=is_rate),
                ]
            )
        )
    pages = report["top_pages"]
    if pages:
        lines += ["", f"## 인기 페이지 (페이지뷰 상위 {len(pages)}개)", ""]
        lines += [_md_row(["페이지", "페이지뷰", "종료율", "평균 체류"]), _md_row(["---"] * 4)]
        for r in pages:
            lines.append(
                _md_row(
                    [
                        r["page_path"],
                        _fmt(r["page_views"]),
                        _fmt(r["exit_rate"], "%"),
                        _fmt(r["avg_time_on_page"], "초"),
                    ]
                )
            )
    sources = report["top_channels"]
    if sources:
        lines += ["", f"## 유입 채널 (세션 상위 {len(sources)}개)", ""]
        lines += [_md_row(["채널", "세션", "비중", "이탈률", "전환율"]), _md_row(["---"] * 5)]
        for r in sources:
            lines.append(
                _md_row(
                    [
                        r["group"],
                        _fmt(r["sessions"]),
                        _fmt(r["session_share"], "%"),
                        _fmt(r["bounce_rate"], "%"),
                        _fmt(r["conversion_rate"], "%"),
                    ]
                )
            )
    drop = report["dropoff"]
    if drop["exit_pages"]:
        lines += ["", "## 이탈", "", "종료율이 높은 페이지", ""]
        lines += [_md_row(["페이지", "종료율", "페이지뷰"]), _md_row(["---"] * 3)]
        for r in drop["exit_pages"]:
            lines.append(
                _md_row([r["page_path"], _fmt(r["exit_rate"], "%"), _fmt(r["page_views"])])
            )
        lines += ["", "세션이 가장 많이 끝난 페이지", ""]
        lines += [_md_row(["페이지", "세션", "비중"]), _md_row(["---"] * 3)]
        for r in drop["ending_pages"]:
            lines.append(
                _md_row([r["page_path"], _fmt(r["sessions"]), _fmt(r["session_share"], "%")])
            )
    funnel = report["funnel"]
    if funnel is not None:
        path = " -> ".join(s["page_path"] for s in funnel["steps"])
        lines += ["", f"## 퍼널 ({path})", ""]
        lines += [_md_row(["단계", "페이지", "세션", "다음 단계 이동률"]), _md_row(["---"] * 4)]
        for s in funnel["steps"]:
            lines.append(
                _md_row(
                    [
                        s["step"],
                        s["page_path"],
                        _fmt(s["sessions"]),
                        _fmt(s["transition_rate"], "%"),
                    ]
                )
            )
    return "\n".join(lines)


def previous_period(start: date, end: date) -> tuple[date, date]:
    """같은 길이의 바로 앞 기간."""
    days = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    return prev_end - timedelta(days=days - 1), prev_end


def build_kpi_report(queries: MetricQueries, start: date, end: date) -> dict[str, Any]:
    prev_start, prev_end = previous_period(start, end)
    funnel = queries.funnel(start, end, DEFAULT_FUNNEL_STEPS)
    if not any(s["sessions"] for s in funnel["steps"]):
        funnel = None
    return {
        "period": _period(start, end),
        "previous_period": _period(prev_start, prev_end),
        "overview": queries.overview(start, end),
        "previous_overview": queries.overview(prev_start, prev_end),
        "top_pages": queries.page_stats(start, end, "views", 5)["pages"],
        "top_channels": queries.traffic_sources(start, end, "channel", 5)["sources"],
        "dropoff": queries.dropoff(start, end, 5),
        "funnel": funnel,
    }


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------

StartDate = Annotated[str, Field(description="시작 날짜 YYYY-MM-DD (Asia/Seoul, 포함)")]
EndDate = Annotated[str, Field(description="종료 날짜 YYYY-MM-DD (Asia/Seoul, 포함)")]
Limit = Annotated[int, Field(description=f"돌려줄 행 수. 1~{MAX_LIMIT}, 기본 {DEFAULT_LIMIT}")]


class MetricsTools:
    def __init__(self, app: Any, settings_provider: Callable[[], Settings]):
        self._app = app
        self._settings = settings_provider

    async def _queries(self) -> MetricQueries:
        user = current_mcp_user()
        # 풀 생성이 DB 에 닿을 수 있어 이벤트 루프 밖에서 만든다
        executor = await asyncio.to_thread(shared_executor, self._app.state, self._settings())
        return MetricQueries(executor, user.sdk_key)

    async def get_overview(self, start_date: StartDate, end_date: EndDate) -> CallToolResult:
        start, end = parse_range(start_date, end_date)
        queries = await self._queries()
        data = await asyncio.to_thread(queries.overview, start, end)
        return _result(summarize_overview(data), data)

    async def get_page_stats(
        self,
        start_date: StartDate,
        end_date: EndDate,
        sort_by: SortBy = "views",
        limit: Limit = DEFAULT_LIMIT,
    ) -> CallToolResult:
        start, end = parse_range(start_date, end_date)
        check_limit(limit)
        queries = await self._queries()
        data = await asyncio.to_thread(queries.page_stats, start, end, sort_by, limit)
        return _result(summarize_pages(data), data)

    async def get_traffic_sources(
        self,
        start_date: StartDate,
        end_date: EndDate,
        group_by: TrafficGroup = "channel",
        limit: Limit = DEFAULT_LIMIT,
    ) -> CallToolResult:
        start, end = parse_range(start_date, end_date)
        check_limit(limit)
        queries = await self._queries()
        data = await asyncio.to_thread(queries.traffic_sources, start, end, group_by, limit)
        return _result(summarize_traffic(data), data)

    async def get_funnel_conversion(
        self,
        start_date: StartDate,
        end_date: EndDate,
        steps: Annotated[
            list[str],
            Field(description="퍼널 단계 페이지 경로 2~10개, 순서대로 (예: /cart, /checkout)"),
        ],
    ) -> CallToolResult:
        start, end = parse_range(start_date, end_date)
        check_steps(steps)
        queries = await self._queries()
        data = await asyncio.to_thread(queries.funnel, start, end, steps)
        return _result(summarize_funnel(data), data)

    async def get_dropoff_summary(
        self, start_date: StartDate, end_date: EndDate, limit: Limit = DEFAULT_LIMIT
    ) -> CallToolResult:
        start, end = parse_range(start_date, end_date)
        check_limit(limit)
        queries = await self._queries()
        data = await asyncio.to_thread(queries.dropoff, start, end, limit)
        return _result(summarize_dropoff(data), data)

    async def compare_periods(
        self,
        metric: CompareMetricName,
        start_date: StartDate,
        end_date: EndDate,
        compare_start_date: Annotated[str, Field(description="비교 기간 시작 YYYY-MM-DD")],
        compare_end_date: Annotated[str, Field(description="비교 기간 종료 YYYY-MM-DD")],
        group_by: CompareGroup = "none",
        limit: Limit = DEFAULT_LIMIT,
    ) -> CallToolResult:
        base = parse_range(start_date, end_date)
        other = parse_range(compare_start_date, compare_end_date, prefix="compare_")
        check_limit(limit)
        spec = q.COMPARE_METRICS[metric]
        if group_by != "none" and group_by not in spec.groups:
            allowed = ", ".join(["none", *spec.groups])
            if not spec.groups:
                reason = "그룹별 값을 합쳐도 전체와 맞지 않거나 집계 테이블에 그룹 컬럼이 없어"
            else:
                reason = f"{spec.table} 에 {group_by} 기준 컬럼이 없어"
            raise ToolError(
                f"'{metric}' 지표는 group_by='{group_by}' 를 지원하지 않는다 ({reason}). "
                f"가능한 group_by: {allowed}"
            )
        queries = await self._queries()
        data = await asyncio.to_thread(queries.compare, metric, group_by, base, other, limit)
        return _result(summarize_compare(data), data)

    async def get_kpi_report(self, start_date: StartDate, end_date: EndDate) -> CallToolResult:
        start, end = parse_range(start_date, end_date)
        queries = await self._queries()
        report = await asyncio.to_thread(build_kpi_report, queries, start, end)
        return _result(render_kpi_markdown(report), report)


def register_metrics_tools(
    mcp: MCPServer[Any], app: Any, settings_provider: Callable[[], Settings]
) -> MetricsTools:
    tools = MetricsTools(app, settings_provider)
    mcp.add_tool(
        tools.get_overview,
        name="get_overview",
        description=(
            "기간의 핵심 지표를 한 번에 돌려준다: 순 방문자(기간 안 중복 제거)와 일별 방문자 합"
            "(대시보드 활성 사용자), 세션, 평균 세션 "
            "시간, 이탈률(이탈 세션/세션, 10초 미만·1페이지 "
            "이하·전환 없음), 참여율(참여 방문자/방문자), 전환 수와 전환율(전환 건수/세션), 매출, "
            "신규·재방문. 처음 현황을 물을 때 쓴다. " + _FRESHNESS
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.get_page_stats,
        name="get_page_stats",
        description=(
            "페이지별 페이지뷰, 세션, 종료율(종료 "
            "수/페이지뷰), 평균 체류 시간(체류 합/페이지뷰, 초), "
            "랜딩 기준 이탈률(그 페이지에서 시작한 세션 중 "
            "이탈 세션 비율)을 sort_by 순으로 돌려준다. "
            "인기 페이지, 종료율·체류 시간이 나쁜 페이지를 찾을 때 쓴다. 랜딩 세션이 없는 페이지의 "
            "bounce_rate 는 null 이다. " + _FRESHNESS
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.get_traffic_sources,
        name="get_traffic_sources",
        description=(
            "유입 경로별(group_by: channel=유입 소스, medium=매체, campaign=캠페인) 세션, 비중, "
            "이탈률(이탈 세션/세션), 참여율, 전환 "
            "수·전환율(전환 건수/세션), 매출을 세션 많은 순으로 "
            "돌려준다. 집계 테이블에 국가 컬럼이 없어 country 는 지원하지 않는다. "
            "users 는 행 합산이라 근사치다. " + _FRESHNESS
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.get_funnel_conversion,
        name="get_funnel_conversion",
        description=(
            "steps 로 준 페이지 경로를 순서대로 이은 "
            "퍼널의 단계별 세션과 다음 단계 이동률을 돌려준다. "
            "이동률 = 다음 페이지로 직접 이동한 세션 / "
            "그 페이지가 포함된 세션이며, 인접 단계 사이를 "
            "곧바로 이동한 세션만 센다. 활성 전환 "
            "이벤트(is_payment, is_signup 등)의 기간 발생 수도 "
            "함께 준다. " + _FRESHNESS
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.get_dropoff_summary,
        name="get_dropoff_summary",
        description=(
            "이탈 지점을 요약한다: 종료율(종료 수/페이지뷰)이 높은 페이지 상위 limit개와, "
            "세션의 마지막 페이지로 가장 많이 끝난 페이지 "
            "상위 limit개(경로가 기록된 세션 대비 비중). "
            "페이지뷰가 적은 페이지는 종료율이 극단적일 수 있으니 page_views 도 함께 본다. "
            + _FRESHNESS
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.compare_periods,
        name="compare_periods",
        description=(
            "같은 지표를 기준 기간(start_date~end_date)과 비교 기간(compare_*)으로 계산해 차이를 "
            "돌려준다. change = 기준 - 비교(비율 지표는 %p), change_pct = 비교 대비 증감률. "
            "지원 지표와 group_by: visitors(none), sessions·conversions·revenue·engagement_rate·"
            "conversion_rate(none/channel/medium/campaign), bounce_rate(none/channel/medium/"
            "campaign/page=랜딩 페이지), page_views·exit_rate·avg_time_on_page(none/page), "
            "avg_session_duration(none). 지원하지 않는 조합은 오류로 사유를 돌려준다. " + _FRESHNESS
        ),
        annotations=_READ_ONLY,
    )
    mcp.add_tool(
        tools.get_kpi_report,
        name="get_kpi_report",
        description=(
            "기간의 KPI 리포트를 Markdown 으로 "
            "돌려준다: 핵심 지표(직전 같은 길이 기간과 비교), 인기 "
            "페이지 상위 5, 유입 채널 상위 5, 이탈 요약, 장바구니-결제 퍼널(/cart, /checkout, "
            "/checkout/success 에 데이터가 있을 때). 보고서 초안이 필요할 때 쓰고, 세부 값은 "
            "structuredContent 로도 준다. " + _FRESHNESS
        ),
        annotations=_READ_ONLY,
    )
    return tools
