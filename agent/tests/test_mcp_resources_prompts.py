"""MCP Resource·Prompt 테스트 (DB 없이)."""

# ruff: noqa: F811  (client·executor 픽스처를 test_mcp_server 에서 가져와 쓴다)
from pathlib import Path

import pytest
import yaml

from app.knowledge.documents import default_catalog
from app.mcp.prompts import EXAMPLE_QUESTIONS
from tests.test_mcp_server import (  # noqa: F401  (client 픽스처가 executor 를 쓴다)
    _auth,
    client,
    executor,
    rpc,
)

TABLES = [d.name for d in default_catalog() if d.kind == "table"]
METRICS = [d.name for d in default_catalog() if d.kind == "metric"]
URIS = {
    "klicklab://catalog/tables": "catalog_tables",
    "klicklab://catalog/metrics": "catalog_metrics",
    "klicklab://catalog/glossary": "catalog_glossary",
    "klicklab://catalog/examples": "catalog_examples",
}
PROMPTS = ["weekly_report", "engagement_drop_analysis", "funnel_bottleneck", "ask_data"]


def result(client, method, params=None):
    r = rpc(client, method, params, headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    return body["result"]


def error(client, method, params):
    r = rpc(client, method, params, headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" in body, body
    return body["error"]


def read(client, uri):
    return result(client, "resources/read", {"uri": uri})["contents"][0]


def prompt_text(client, name, arguments):
    res = result(client, "prompts/get", {"name": name, "arguments": arguments})
    assert len(res["messages"]) == 1 and res["messages"][0]["role"] == "user"
    return res["messages"][0]["content"]["text"]


def prompt_error(client, name, arguments):
    return error(client, "prompts/get", {"name": name, "arguments": arguments})["message"]


# ---------------------------------------------------------------------------
# 목록
# ---------------------------------------------------------------------------


def test_resources_are_listed_with_metadata(client):
    items = result(client, "resources/list")["resources"]
    by_uri = {i["uri"]: i for i in items}
    assert set(by_uri) == set(URIS)
    for uri, name in URIS.items():
        item = by_uri[uri]
        assert item["name"] == name
        assert item["title"] and item["description"]
        assert item["mimeType"] == "text/markdown"


def test_resource_template_is_listed(client):
    items = result(client, "resources/templates/list")["resourceTemplates"]
    assert [i["uriTemplate"] for i in items] == ["klicklab://catalog/tables/{name}"]
    assert items[0]["name"] and items[0]["title"] and items[0]["description"]
    assert items[0]["mimeType"] == "text/markdown"


def test_prompts_are_listed_with_argument_descriptions(client):
    items = {i["name"]: i for i in result(client, "prompts/list")["prompts"]}
    assert set(items) == set(PROMPTS)
    expected_args = {
        "weekly_report": ["week_start"],
        "engagement_drop_analysis": [
            "base_start_date",
            "base_end_date",
            "compare_start_date",
            "compare_end_date",
        ],
        "funnel_bottleneck": ["start_date", "end_date", "steps"],
        "ask_data": ["question"],
    }
    for name, item in items.items():
        assert item["title"] and item["description"]
        assert [a["name"] for a in item["arguments"]] == expected_args[name]
        assert all(a["description"] and a["required"] for a in item["arguments"])


def test_server_instructions_mention_resources_and_prompts(client):
    init = result(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    )
    assert "klicklab://catalog" in init["instructions"] and "prompt" in init["instructions"]


# ---------------------------------------------------------------------------
# Resource 읽기
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("uri", list(URIS))
def test_resources_are_markdown(client, uri):
    content = read(client, uri)
    assert content["mimeType"] == "text/markdown"
    text = content["text"]
    assert text.startswith("# ")
    assert "name:" not in text and "aliases:" not in text  # YAML 원문이 아니다


def test_tables_resource_lists_every_table(client):
    text = read(client, "klicklab://catalog/tables")["text"]
    for name in TABLES:
        assert f"`{name}`" in text


def test_metrics_resource_lists_every_metric_with_formula(client):
    text = read(client, "klicklab://catalog/metrics")["text"]
    for name in METRICS:
        assert f"`{name}`" in text
    assert text.count("```sql") == len(METRICS)
    assert text.count("```") % 2 == 0
    assert "NULLIF(sum(sessions), 0)" in text


def test_glossary_and_examples_cover_catalog(client):
    glossary = read(client, "klicklab://catalog/glossary")["text"]
    examples = read(client, "klicklab://catalog/examples")["text"]
    for d in default_catalog():
        if d.kind == "glossary":
            assert f"## {d.title}" in glossary
        if d.kind == "example":
            assert f"## {d.title}" in examples


@pytest.mark.parametrize("name", TABLES)
def test_table_template_returns_columns(client, name):
    doc = next(d for d in default_catalog() if d.key == ("table", name))
    content = read(client, f"klicklab://catalog/tables/{name}")
    assert content["mimeType"] == "text/markdown"
    assert content["text"].startswith(f"# 테이블 `{name}`")
    for column in doc.metadata["columns"]:
        assert f"`{column} " in content["text"]


@pytest.mark.parametrize(
    "name",
    [
        "no_such_table",
        "..",
        "%2E%2E",
        "..%2Fsecrets",
        "a%2Fb",
        "%2Fetc%2Fpasswd",
        "agg_page_daily%00",
        "../../app/config",
    ],
)
def test_table_template_rejects_unknown_and_path_like_names(client, name):
    err = error(client, "resources/read", {"uri": f"klicklab://catalog/tables/{name}"})
    assert err["message"]
    assert "컬럼" not in err["message"]  # 테이블 내용이 새지 않는다


def test_unknown_table_error_lists_available_names(client):
    err = error(client, "resources/read", {"uri": "klicklab://catalog/tables/nope"})
    for name in TABLES:
        assert name in err["message"]


# ---------------------------------------------------------------------------
# Prompt 본문
# ---------------------------------------------------------------------------


def test_weekly_report_computes_current_and_previous_week(client):
    text = prompt_text(client, "weekly_report", {"week_start": "2026-11-23"})
    assert 'get_kpi_report(start_date="2026-11-23", end_date="2026-11-29")' in text
    for part in (
        'start_date="2026-11-23"',
        'end_date="2026-11-29"',
        'compare_start_date="2026-11-16"',
        'compare_end_date="2026-11-22"',
    ):
        assert part in text
    assert "compare_periods" in text
    assert "conversion_rate" in text
    assert 'group_by="channel"' in text and "visitors 는 그룹별로" in text
    assert "조회 결과에서만" in text or "tool 조회 결과에서만" in text
    assert "submit_report" not in text


def test_weekly_report_crosses_month_and_year(client):
    text = prompt_text(client, "weekly_report", {"week_start": "2027-01-03"})
    assert 'end_date="2027-01-09"' in text
    assert 'compare_start_date="2026-12-27"' in text and 'compare_end_date="2027-01-02"' in text


def test_engagement_drop_analysis_body(client):
    text = prompt_text(
        client,
        "engagement_drop_analysis",
        {
            "base_start_date": "2026-11-27",
            "base_end_date": "2026-11-27",
            "compare_start_date": "2026-11-20",
            "compare_end_date": "2026-11-26",
        },
    )
    for part in ("get_page_stats", "run_sql", "search_knowledge", "describe_table"):
        assert part in text
    assert 'start_date="2026-11-27", end_date="2026-11-27"' in text
    assert 'start_date="2026-11-20", end_date="2026-11-26"' in text
    assert "device_type" in text and "traffic_source" in text
    assert "예산" not in text and "submit_report" not in text


def test_funnel_bottleneck_body(client):
    text = prompt_text(
        client,
        "funnel_bottleneck",
        {
            "start_date": "2026-11-01",
            "end_date": "2026-11-30",
            "steps": " /cart, /checkout ,/checkout/success ",
        },
    )
    assert (
        'get_funnel_conversion(start_date="2026-11-01", end_date="2026-11-30", '
        'steps=["/cart", "/checkout", "/checkout/success"])' in text
    )
    assert 'get_dropoff_summary(start_date="2026-11-01", end_date="2026-11-30"' in text


def test_ask_data_body(client):
    text = prompt_text(client, "ask_data", {"question": "지난주 가장 인기 있던 페이지는?"})
    assert "질문: 지난주 가장 인기 있던 페이지는?" in text
    for tool in ("search_knowledge", "describe_table", "run_sql", "get_overview", "get_kpi_report"):
        assert tool in text
    for q in EXAMPLE_QUESTIONS:
        assert q in text


def test_example_questions_exist_in_eval_dataset():
    path = Path(__file__).parent.parent / "evals" / "datasets" / "analysis_questions.yaml"
    if not path.exists():
        pytest.skip("evals 데이터셋이 없다")
    questions = {i["question"] for i in yaml.safe_load(path.read_text(encoding="utf-8"))}
    assert set(EXAMPLE_QUESTIONS) <= questions


# ---------------------------------------------------------------------------
# Prompt 인자 검증
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("week_start", "message"),
    [
        ("2026/11/23", "YYYY-MM-DD"),
        ("20261123", "YYYY-MM-DD"),
        ("2026-02-30", "존재하지 않는"),
        ("", "YYYY-MM-DD"),
    ],
)
def test_weekly_report_rejects_bad_date(client, week_start, message):
    assert message in prompt_error(client, "weekly_report", {"week_start": week_start})


def test_weekly_report_requires_argument(client):
    assert "week_start" in prompt_error(client, "weekly_report", {})


def _drop(**override):
    args = {
        "base_start_date": "2026-11-27",
        "base_end_date": "2026-11-28",
        "compare_start_date": "2026-11-20",
        "compare_end_date": "2026-11-26",
    }
    return {**args, **override}


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"base_start_date": "11-27"}, "base_start_date"),
        ({"compare_end_date": "2026-13-01"}, "compare_end_date"),
        ({"base_start_date": "2026-11-29"}, "base_start_date(2026-11-29)"),
        ({"compare_start_date": "2026-11-27"}, "compare_start_date(2026-11-27)"),
        ({"base_start_date": "2025-01-01"}, "최대 366일"),
        ({"compare_start_date": "2025-01-01"}, "최대 366일"),
    ],
)
def test_engagement_drop_rejects_bad_ranges(client, override, message):
    assert message in prompt_error(client, "engagement_drop_analysis", _drop(**override))


def _funnel(**override):
    args = {"start_date": "2026-11-01", "end_date": "2026-11-30", "steps": "/a,/b"}
    return {**args, **override}


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"start_date": "2026-11-31"}, "존재하지 않는"),
        ({"start_date": "2026-12-01"}, "start_date(2026-12-01)"),
        ({"start_date": "2025-01-01"}, "최대 366일"),
        ({"steps": "/only"}, "2~10개"),
        ({"steps": ""}, "2~10개"),
        ({"steps": ",,"}, "2~10개"),
        ({"steps": ",".join(f"/p{i}" for i in range(11))}, "2~10개"),
        ({"steps": "/a,cart"}, "/로 시작"),
        ({"steps": "/a,/" + "x" * 200}, "최대 200자"),
    ],
)
def test_funnel_bottleneck_rejects_bad_input(client, override, message):
    assert message in prompt_error(client, "funnel_bottleneck", _funnel(**override))


def test_funnel_accepts_boundaries(client):
    ten = ",".join(f"/p{i}" for i in range(10))
    assert "/p9" in prompt_text(client, "funnel_bottleneck", _funnel(steps=ten))
    assert prompt_text(client, "funnel_bottleneck", _funnel(start_date="2025-11-30"))


def test_ask_data_rejects_blank_question(client):
    assert "비어" in prompt_error(client, "ask_data", {"question": "   "})


# ---------------------------------------------------------------------------
# 인증
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("resources/list", {}),
        ("resources/templates/list", {}),
        ("resources/read", {"uri": "klicklab://catalog/tables"}),
        ("prompts/list", {}),
        ("prompts/get", {"name": "ask_data", "arguments": {"question": "x"}}),
    ],
)
def test_requires_token(client, method, params):
    assert rpc(client, method, params).status_code == 401
    assert rpc(client, method, params, headers={"Authorization": "Bearer bad"}).status_code == 401
