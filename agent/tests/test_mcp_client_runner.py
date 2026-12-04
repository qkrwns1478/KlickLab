"""MCP 외부 클라이언트 평가 러너: LLM 과 서버 없이 가짜로 확인한다."""

import json
from datetime import date
from types import SimpleNamespace

import pytest

from app.llm import ChatResult, LLMError, ToolCall, Usage
from evals import datasets
from evals.mcp_client_runner import (
    FINAL_NOTICE,
    OVER_LIMIT_MESSAGE,
    ToolOutcome,
    evidence_steps,
    run_question,
    score,
    system_prompt,
    to_answer,
    to_function_schemas,
    tool_message,
)


def _tool(name="get_overview", description="개요", schema=None):
    return SimpleNamespace(
        name=name,
        description=description,
        input_schema=schema or {"type": "object", "properties": {"start_date": {"type": "string"}}},
    )


class FakeLLM:
    """미리 정한 응답을 차례로 돌려주고 받은 요청을 기록한다."""

    model = "fake"
    provider = "fake"

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.requests.append({"messages": json.loads(json.dumps(messages)), **kwargs})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _calls(*names, usage=None):
    calls = [
        ToolCall(f"c{i}", name, '{"start_date": "2026-12-01"}') for i, name in enumerate(names)
    ]
    return ChatResult("", tool_calls=calls, usage=usage or Usage(10, 5))


def _answer(text, usage=None):
    return ChatResult(text, usage=usage or Usage(20, 10))


class FakeCaller:
    def __init__(self, outcomes=None):
        self.calls: list[tuple[str, dict]] = []
        self.outcomes = outcomes or {}

    async def __call__(self, name, arguments):
        self.calls.append((name, arguments))
        outcome = self.outcomes.get(name, ToolOutcome('{"ok": 1}', {"ok": 1}))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_to_function_schemas_maps_name_description_and_input_schema():
    schemas = to_function_schemas([_tool(), _tool("run_sql", "SQL 실행", None)])
    assert schemas[0] == {
        "type": "function",
        "function": {
            "name": "get_overview",
            "description": "개요",
            "parameters": {
                "type": "object",
                "properties": {"start_date": {"type": "string"}},
            },
        },
    }
    assert [s["function"]["name"] for s in schemas] == ["get_overview", "run_sql"]


def test_to_function_schemas_fills_missing_description_and_schema():
    tool = SimpleNamespace(name="x", description=None, input_schema=None)
    function = to_function_schemas([tool])[0]["function"]
    assert function["description"] == ""
    assert function["parameters"] == {"type": "object", "properties": {}}


def test_system_prompt_uses_only_server_instructions_prompt_and_today():
    text = system_prompt("서버 안내", "ask_data 본문", date(2026, 12, 4))
    assert text.startswith("서버 안내\n\nask_data 본문")
    assert text.endswith("오늘은 2026-12-04(금요일)이다.")
    assert "서버 안내" not in system_prompt("", "본문", date(2026, 12, 4))


def test_tool_message_dedupes_text_equal_to_structured_content():
    call = ToolCall("c1", "get_overview", "{}")
    same = tool_message(call, ToolOutcome('{"a": 1}', {"a": 1}))
    assert same == {"role": "tool", "tool_call_id": "c1", "content": '{"a": 1}'}
    different = tool_message(call, ToolOutcome("요약", {"a": 1}))
    assert different["content"] == '요약\n{"a": 1}'
    error = tool_message(call, ToolOutcome("잘못된 인자", None, True))
    assert error["content"] == "오류: 잘못된 인자"


async def test_run_question_passes_tool_results_back_to_model():
    llm = FakeLLM(_calls("get_overview"), _answer("결론"))
    caller = FakeCaller({"get_overview": ToolOutcome("{}", {"visitors": 7})})
    schemas = to_function_schemas([_tool()])

    out = await run_question(llm, schemas, caller, "시스템", "질문", max_calls=3)

    assert out.answer == "결론"
    assert caller.calls == [("get_overview", {"start_date": "2026-12-01"})]
    assert [s.tool for s in out.steps] == ["get_overview"]
    assert out.steps[0].structured == {"visitors": 7}
    assert out.llm_calls == 2
    assert out.usage == Usage(30, 15)
    first, second = llm.requests
    assert first["tools"] == schemas and first["tool_choice"] == "auto"
    roles = [m["role"] for m in second["messages"]]
    assert roles == ["system", "user", "assistant", "tool"]
    assert second["messages"][3]["tool_call_id"] == "c0"
    assert "visitors" in second["messages"][3]["content"]
    assert second["messages"][0]["content"] == "시스템"
    assert second["tools"] == schemas  # 상한 전에는 계속 tool 을 줄 수 있다


async def test_run_question_stops_calling_tools_at_the_limit():
    llm = FakeLLM(_calls("a"), _calls("b"), _answer("여기까지"))
    caller = FakeCaller()

    out = await run_question(llm, [], caller, "s", "q", max_calls=2)

    assert [c[0] for c in caller.calls] == ["a", "b"]  # 세 번째 호출은 실행하지 않는다
    assert out.limit_hit and out.answer == "여기까지"
    assert out.llm_calls == 3  # 상한 직후 한 번 더 호출해 답을 받는다
    final = llm.requests[2]
    assert final["tools"] is None and final["tool_choice"] is None
    assert final["messages"][-1] == {"role": "user", "content": FINAL_NOTICE}


async def test_run_question_rejects_extra_calls_from_one_response():
    llm = FakeLLM(_calls("a", "b", "c"), _answer("끝"))
    caller = FakeCaller()

    out = await run_question(llm, [], caller, "s", "q", max_calls=2)

    assert [c[0] for c in caller.calls] == ["a", "b"]
    assert out.limit_hit and len(out.steps) == 2
    tool_messages = [m for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 3  # 모든 호출 id 에 결과가 있어야 한다
    assert tool_messages[2]["content"] == OVER_LIMIT_MESSAGE


async def test_run_question_returns_tool_errors_to_the_model():
    llm = FakeLLM(_calls("a", "b"), _answer("고쳤다"))
    caller = FakeCaller(
        {"a": ToolOutcome("잘못된 기간", None, True), "b": RuntimeError("연결 끊김")}
    )

    out = await run_question(llm, [], caller, "s", "q")

    assert [s.is_error for s in out.steps] == [True, True]
    contents = [m["content"] for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert contents[0] == "오류: 잘못된 기간"
    assert "연결 끊김" in contents[1]
    assert out.answer == "고쳤다"


async def test_run_question_reports_invalid_arguments_without_calling():
    bad = ChatResult("", tool_calls=[ToolCall("c0", "a", "not json")])
    llm = FakeLLM(bad, _answer("끝"))
    caller = FakeCaller()

    out = await run_question(llm, [], caller, "s", "q")

    assert caller.calls == []
    assert out.steps[0].is_error


async def test_run_question_records_llm_error_and_retries_one_empty_answer():
    out = await run_question(FakeLLM(LLMError("한도", status=429)), [], FakeCaller(), "s", "q")
    assert out.error == "한도" and out.answer == ""

    retried = await run_question(FakeLLM(_answer(""), _answer("답")), [], FakeCaller(), "s", "q")
    assert retried.answer == "답" and retried.llm_calls == 2
    gave_up = await run_question(FakeLLM(_answer(""), _answer("")), [], FakeCaller(), "s", "q")
    assert gave_up.answer == "" and gave_up.llm_calls == 2


async def test_score_uses_rule_judge_and_tool_trace():
    item = next(i for i in datasets.load(datasets.ANALYSIS) if i["id"] == "diag-05")
    keyword = " ".join(group[0] for group in item["facts"][0]["keywords"])
    llm = FakeLLM(_calls("get_traffic_sources"), _answer(f"결론: {keyword}"))
    caller = FakeCaller({"get_traffic_sources": ToolOutcome("표", None, True)})
    transcript = await run_question(llm, [], caller, "s", item["question"])

    result = score(item, {}, transcript)

    assert result.passed and result.found == [item["facts"][0]["id"]]
    assert result.tool_sequence == ["get_traffic_sources"]
    assert result.tool_errors == ["1:get_traffic_sources: 표"]
    assert result.status == "answered"
    assert result.prompt_tokens == 30

    empty = score(
        item, {}, await run_question(FakeLLM(_answer(""), _answer("")), [], caller, "s", "q")
    )
    assert not empty.passed and empty.status == "no_answer"


@pytest.mark.parametrize("answer", ["", None])
def test_to_answer_is_none_without_text(answer):
    from evals.mcp_client_runner import Transcript

    assert to_answer(Transcript(answer=answer or "")) is None


async def test_evidence_steps_keeps_run_sql_rows_and_wraps_structured_tools():
    sql_data = {"sql": "SELECT 1", "columns": ["a"], "rows": [[1]], "rowCount": 1}
    llm = FakeLLM(
        ChatResult(
            "",
            tool_calls=[
                ToolCall("c0", "run_sql", '{"sql": "SELECT 1"}'),
                ToolCall("c1", "get_overview", "{}"),
                ToolCall("c2", "describe_table", "{}"),
            ],
        ),
        _answer("끝"),
    )
    caller = FakeCaller(
        {
            "run_sql": ToolOutcome("", sql_data),
            "get_overview": ToolOutcome("", {"visitors": 3}),
            "describe_table": ToolOutcome("오류", None, True),
        }
    )
    transcript = await run_question(llm, [], caller, "s", "q")

    evidence = evidence_steps(transcript)

    assert sorted(evidence) == [1, 2]  # 오류 호출은 근거가 아니다
    assert evidence[1]["output"] == sql_data
    assert evidence[2]["output"]["sql"] == "get_overview({})"
    assert "visitors" in evidence[2]["output"]["rows"][0][0]
    assert to_answer(transcript)["findings"][0]["evidence"] == [1, 2]
