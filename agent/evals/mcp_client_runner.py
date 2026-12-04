"""MCP 외부 클라이언트 평가: 대표 질문을 MCP tool 만으로 답할 수 있는가.

내부 Tool Loop(app/agent/loop.py)를 쓰지 않는다. 외부 클라이언트(예: 다른 LLM 앱)를 흉내 내어
agent 의 /mcp(Streamable HTTP)에 접속하고, tools/list 로 받은 tool 정의를 LLM 의 function 스키마로
넘긴다. 모델이 고른 tool 은 MCP tools/call 로 실행한다. 시스템 프롬프트는 서버가 initialize 에서 준
instructions, ask_data prompt 본문, 오늘 날짜 한 줄뿐이다 (내부 에이전트 프롬프트·스키마 문서 없음).

채점은 원인 분석 평가(run_eval analysis)와 같다.
rule_judge 통과 여부가 통과율이고, LLMJudge 는 참고 지표다.

    cd agent
    # agent 를 띄운 뒤 (JWT 또는 klk_ 토큰은 환경변수 MCP_EVAL_TOKEN 이나 --token-file 로 준다)
    .venv/Scripts/python -m evals.mcp_client_runner --url http://127.0.0.1:8010/mcp/ \
        --ids diag-01 diag-05 --price 5 20 --label trial

결과는 evals/reports/ 에 Markdown 과 JSON 으로 남긴다.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from app.agent.text_to_sql import today_kst
from app.config import Settings
from app.llm import ChatResult, LLMClient, LLMError, ToolCall, Usage, build_llm_client
from app.llm.pricing import Pricing
from evals import datasets, report
from evals.judges import LLMJudge, rule_judge
from evals.report import Price, cell
from evals.run_eval import fact_values, make_executor

DEFAULT_URL = "http://127.0.0.1:8000/mcp/"
MAX_TOOL_CALLS = 12  # 질문당 tool 호출 상한. 넘으면 지금까지의 결과로 답하게 한다
MAX_ANSWER_TOKENS = 8192
EVIDENCE_CHARS = 6000  # 정형 tool 결과를 심판 모델에게 보여 줄 최대 글자 수
WEEKDAYS = "월화수목금토일"
OVER_LIMIT_MESSAGE = (
    f"tool 호출 상한({MAX_TOOL_CALLS}회)에 도달해 실행하지 않았다. 지금까지의 결과만으로 답하라."
)
FINAL_NOTICE = (
    f"tool 호출 상한({MAX_TOOL_CALLS}회)에 도달했다. 더 조회하지 말고 지금까지의 결과로 답하라. "
    "확인하지 못한 것은 확인하지 못했다고 밝힌다."
)


# ---------------------------------------------------------------------------
# MCP 접속
# ---------------------------------------------------------------------------


@dataclass
class ToolOutcome:
    """tools/call 한 번의 결과."""

    text: str = ""
    structured: dict[str, Any] | None = None
    is_error: bool = False


class ToolCaller(Protocol):
    async def __call__(self, name: str, arguments: dict[str, Any]) -> ToolOutcome: ...


@dataclass
class McpConnection:
    """접속 직후 받아 오는 것: 서버 안내문, tool 정의, 호출 함수."""

    instructions: str
    tools: list[Any]
    call: ToolCaller
    prompt: Callable[[str, dict[str, str]], Awaitable[str]]


async def open_connection(stack: AsyncExitStack, url: str, token: str) -> McpConnection:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=120.0)
    await stack.enter_async_context(http)
    transport = streamable_http_client(url, http_client=http)
    client = await stack.enter_async_context(Client(transport))
    listed = await client.list_tools()

    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        result = await client.call_tool(name, arguments)
        text = "\n".join(
            getattr(block, "text", "") for block in result.content or [] if hasattr(block, "text")
        )
        return ToolOutcome(text, result.structured_content, bool(result.is_error))

    async def prompt(name: str, arguments: dict[str, str]) -> str:
        got = await client.get_prompt(name, arguments)
        return "\n\n".join(
            getattr(m.content, "text", "") for m in got.messages if hasattr(m.content, "text")
        )

    return McpConnection(client.instructions or "", list(listed.tools), call, prompt)


# ---------------------------------------------------------------------------
# 변환
# ---------------------------------------------------------------------------


def to_function_schemas(tools: list[Any]) -> list[dict[str, Any]]:
    """MCP tool 정의(name, description, input_schema) → OpenAI function 스키마."""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": t.input_schema or {"type": "object", "properties": {}},
            },
        }
        for t in tools
    ]


def system_prompt(instructions: str, ask_data_body: str, today: Any) -> str:
    """서버가 준 안내문 + ask_data prompt 본문 + 오늘 날짜(클라이언트가 아는 값)."""
    weekday = WEEKDAYS[today.weekday()]
    return "\n\n".join(
        part
        for part in (
            instructions.strip(),
            ask_data_body.strip(),
            f"오늘은 {today.isoformat()}({weekday}요일)이다.",
        )
        if part
    )


def tool_message(call: ToolCall, outcome: ToolOutcome) -> dict[str, Any]:
    """tool 결과를 모델에게 돌려줄 메시지. 텍스트가 structuredContent 와 같으면 한 번만 쓴다."""
    content = outcome.text
    if outcome.structured is not None and not _same_json(content, outcome.structured):
        structured = json.dumps(outcome.structured, ensure_ascii=False, default=str)
        content = f"{content}\n{structured}".strip()
    if outcome.is_error and not content.startswith("오류"):
        content = f"오류: {content}"
    return {"role": "tool", "tool_call_id": call.id, "content": content}


def _same_json(text: str, value: Any) -> bool:
    try:
        return json.loads(text) == value
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# 질문 하나 실행
# ---------------------------------------------------------------------------


@dataclass
class ToolStep:
    seq: int
    tool: str
    arguments: dict[str, Any]
    is_error: bool
    result_chars: int
    structured: dict[str, Any] | None = None
    text: str = ""
    elapsed_ms: int = 0


@dataclass
class Transcript:
    answer: str = ""
    steps: list[ToolStep] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    llm_calls: int = 0
    limit_hit: bool = False  # 호출 상한 때문에 답을 강제했다
    error: str | None = None
    latency_ms: int = 0


def parse_arguments(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


async def run_question(
    llm: LLMClient,
    tools: list[dict[str, Any]],
    call_tool: ToolCaller,
    system: str,
    question: str,
    *,
    max_calls: int = MAX_TOOL_CALLS,
    reasoning_effort: str | None = None,
) -> Transcript:
    """모델이 tool 을 고르고 결과를 받는 일을 max_calls 번까지 반복한 뒤 답을 받는다."""
    out = Transcript()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]
    started = time.monotonic()
    params: dict[str, Any] = {"max_tokens": MAX_ANSWER_TOKENS}
    if reasoning_effort:
        params["reasoning_effort"] = reasoning_effort
    empty = 0
    try:
        while True:
            exhausted = len(out.steps) >= max_calls
            chat: ChatResult = await llm.chat(
                messages,
                tools=None if exhausted else tools,
                tool_choice=None if exhausted else "auto",
                **params,
            )
            out.llm_calls += 1
            out.usage += chat.usage
            if not chat.tool_calls:
                out.answer = chat.content
                if not out.answer and empty < 1:
                    empty += 1  # tool 호출도 답도 없는 빈 응답은 한 번 더 받는다
                    continue
                break
            messages.append(chat.assistant_message())
            for call in chat.tool_calls:
                messages.append(await _execute(out, call, call_tool, max_calls))
            if len(out.steps) >= max_calls:
                out.limit_hit = True
                messages.append({"role": "user", "content": FINAL_NOTICE})
    except LLMError as e:
        out.error = str(e)[:300]
    out.latency_ms = int((time.monotonic() - started) * 1000)
    return out


async def _execute(
    out: Transcript, call: ToolCall, call_tool: ToolCaller, max_calls: int
) -> dict[str, Any]:
    if len(out.steps) >= max_calls:  # 한 응답에 여러 호출이 와서 상한을 넘는 경우
        out.limit_hit = True
        return {"role": "tool", "tool_call_id": call.id, "content": OVER_LIMIT_MESSAGE}
    arguments = parse_arguments(call.arguments)
    step = ToolStep(len(out.steps) + 1, call.name, arguments or {}, False, 0)
    out.steps.append(step)
    if arguments is None:
        outcome = ToolOutcome("tool 인자가 JSON 객체가 아니다.", None, True)
    else:
        started = time.monotonic()
        try:
            outcome = await call_tool(call.name, arguments)
        except Exception as e:  # MCP 오류(인자 검증, 호출 제한 등)도 모델에게 돌려줘 고치게 한다
            outcome = ToolOutcome(str(e)[:1000], None, True)
        step.elapsed_ms = int((time.monotonic() - started) * 1000)
    message = tool_message(call, outcome)
    step.is_error = outcome.is_error
    step.structured = outcome.structured
    step.text = outcome.text
    step.result_chars = len(message["content"])
    return message


# ---------------------------------------------------------------------------
# 채점 어댑터
# ---------------------------------------------------------------------------


def to_answer(transcript: Transcript) -> dict[str, Any] | None:
    """자유 서술 답변을 채점기가 읽는 형식(summary + findings)으로 바꾼다.

    규칙 채점은 summary 와 claim 의 텍스트만 본다. 심판 모델에게는 답변 전체를 주장 하나로 주고,
    성공한 tool 결과 전부를 근거로 연결한다.
    """
    if not transcript.answer:
        return None
    evidence = [s.seq for s in transcript.steps if not s.is_error]
    return {
        "summary": transcript.answer,
        "findings": [{"claim": transcript.answer, "evidence": evidence}],
    }


def evidence_steps(transcript: Transcript) -> dict[int, dict[str, Any]]:
    """심판 모델이 읽는 근거. run_sql 은 SQL·열·행 그대로, 정형 tool 은 호출 인자와 결과 JSON."""
    evidence: dict[int, dict[str, Any]] = {}
    for step in transcript.steps:
        if step.is_error:
            continue
        data = step.structured or {}
        if step.tool == "run_sql" and "rows" in data:
            evidence[step.seq] = {"output": data}
            continue
        shown = json.dumps(data or step.text, ensure_ascii=False, default=str)[:EVIDENCE_CHARS]
        call = f"{step.tool}({json.dumps(step.arguments, ensure_ascii=False)})"
        evidence[step.seq] = {
            "output": {"sql": call, "columns": ["result"], "rows": [[shown]], "rowCount": 1}
        }
    return evidence


# ---------------------------------------------------------------------------
# 평가
# ---------------------------------------------------------------------------


@dataclass
class McpResult:
    id: str
    question: str
    passed: bool = False
    found: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    required: int = 1
    values: dict[str, Any] = field(default_factory=dict)
    answer: str = ""
    tool_sequence: list[str] = field(default_factory=list)
    tool_errors: list[str] = field(default_factory=list)  # 오류가 난 호출 "seq:tool: 사유"
    limit_hit: bool = False
    status: str = "answered"  # answered | no_answer | llm_error
    error: str | None = None
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None
    latency_ms: int = 0
    judge_grounded: float | None = None
    judge_fact_coverage: float | None = None
    judge_comment: str = ""
    judge_error: str | None = None
    unsupported_claims: list[str] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)


def cost_of(usage: Usage, price: Price | None, pricing: Pricing, model: str) -> float | None:
    if price is not None:
        return price.cost(usage.prompt_tokens, usage.completion_tokens)
    known = pricing.cost(model, usage)
    return known.total if known else None


def score(item: dict[str, Any], values: dict[str, Any], transcript: Transcript) -> McpResult:
    """실행 기록 → 결과. 통과 판정은 rule_judge 다 (run_eval analysis 와 같다)."""
    answer = to_answer(transcript)
    verdict = rule_judge(answer, item, values)
    out = McpResult(item["id"], item["question"])
    out.found, out.missing, out.required = verdict.found, verdict.missing, verdict.required
    out.passed = verdict.passed
    out.values = values
    out.answer = transcript.answer
    out.tool_sequence = [s.tool for s in transcript.steps]
    out.tool_errors = [
        f"{s.seq}:{s.tool}: {(s.text or '')[:160]}" for s in transcript.steps if s.is_error
    ]
    out.limit_hit = transcript.limit_hit
    out.error = transcript.error
    out.status = "llm_error" if transcript.error else ("answered" if answer else "no_answer")
    out.llm_calls = transcript.llm_calls
    out.prompt_tokens = transcript.usage.prompt_tokens
    out.completion_tokens = transcript.usage.completion_tokens
    out.reasoning_tokens = transcript.usage.reasoning_tokens
    out.latency_ms = transcript.latency_ms
    out.steps = [
        {k: v for k, v in asdict(s).items() if k not in ("text",)} | {"text": s.text[:2000]}
        for s in transcript.steps
    ]
    return out


async def judge_result(
    out: McpResult, judge: LLMJudge, item: dict[str, Any], transcript: Transcript
) -> Usage:
    try:
        verdict = await judge.judge(
            item["question"], to_answer(transcript), evidence_steps(transcript), item["facts"]
        )
    except LLMError as e:
        out.judge_error = str(e)[:200]
        return Usage()
    out.judge_grounded = verdict.grounded
    out.judge_fact_coverage = verdict.fact_coverage
    out.judge_comment = verdict.comment
    out.judge_error = verdict.error
    out.unsupported_claims = [
        f"{c.get('index')}: {c.get('reason', '')}" for c in verdict.claims if not c.get("supported")
    ]
    return verdict.usage


async def evaluate(
    items: list[dict[str, Any]],
    settings: Settings,
    *,
    url: str,
    token: str,
    judge: LLMJudge | None,
    price: Price | None,
    max_calls: int,
    reasoning_effort: str | None,
) -> tuple[list[McpResult], dict[str, Any]]:
    executor = make_executor(settings)
    llm = build_llm_client(settings)
    pricing = Pricing.from_settings(settings)
    results: list[McpResult] = []
    judge_usage = Usage()
    meta: dict[str, Any] = {}
    try:
        async with AsyncExitStack() as stack:
            conn = await open_connection(stack, url, token)
            schemas = to_function_schemas(conn.tools)
            meta = {
                "tools": [t.name for t in conn.tools],
                "instructions_chars": len(conn.instructions),
            }
            today = today_kst()
            for item in items:
                body = await conn.prompt("ask_data", {"question": item["question"]})
                system = system_prompt(conn.instructions, body, today)
                values = await asyncio.to_thread(fact_values, item, executor)
                transcript = await run_question(
                    llm, schemas, conn.call, system, item["question"],
                    max_calls=max_calls, reasoning_effort=reasoning_effort,
                )  # fmt: skip
                out = score(item, values, transcript)
                out.cost_usd = cost_of(transcript.usage, price, pricing, llm.model)
                if judge is not None and transcript.answer:
                    judge_usage += await judge_result(out, judge, item, transcript)
                results.append(out)
                print(
                    f"[{'pass' if out.passed else 'fail':>4}] {out.id:<8} {out.status:<10} "
                    f"tools {len(out.tool_sequence):>2}  "
                    f"facts {len(out.found)}/{len(item['facts'])}"
                    f"  tokens {out.prompt_tokens + out.completion_tokens:,}"
                    f"  cost {_usd(out.cost_usd)}",
                    flush=True,
                )
    finally:
        await llm.aclose()
        executor.close()
        if judge is not None:
            await judge.aclose()
    meta["judge_usage"] = asdict(judge_usage)
    meta["judge_cost_usd"] = cost_of(judge_usage, price, pricing, llm.model)
    return results, meta


# ---------------------------------------------------------------------------
# 보고서
# ---------------------------------------------------------------------------


def _usd(value: float | None) -> str:
    return "-" if value is None else f"${value:.4f}"


def summarize(results: list[McpResult], meta: dict[str, Any]) -> dict[str, Any]:
    n = len(results) or 1
    grounded = [r.judge_grounded for r in results if r.judge_grounded is not None]
    costs = [r.cost_usd for r in results]
    total_cost = None if any(c is None for c in costs) else round(sum(costs), 4)  # type: ignore[arg-type]
    judge_cost = meta.get("judge_cost_usd")
    return {
        "total": len(results),
        "passed": sum(r.passed for r in results),
        "pass_rate": round(sum(r.passed for r in results) / n * 100, 1),
        "fact_coverage": round(
            sum(len(r.found) / max(len(r.found) + len(r.missing), 1) for r in results) / n * 100, 1
        ),
        "judge_grounded": round(sum(grounded) / len(grounded) * 100, 1) if grounded else None,
        "tool_calls_avg": round(sum(len(r.tool_sequence) for r in results) / n, 1),
        "tool_errors": sum(len(r.tool_errors) for r in results),
        "limit_hits": sum(r.limit_hit for r in results),
        "prompt_tokens": sum(r.prompt_tokens for r in results),
        "completion_tokens": sum(r.completion_tokens for r in results),
        "reasoning_tokens": sum(r.reasoning_tokens for r in results),
        "cost_usd": total_cost,
        "judge_cost_usd": judge_cost,
        "cost_per_question_usd": None if total_cost is None else round(total_cost / n, 4),
        "latency_ms_avg": round(sum(r.latency_ms for r in results) / n),
    }


def mcp_report(
    results: list[McpResult],
    settings: Settings,
    meta: dict[str, Any],
    *,
    url: str,
    judge_model: str | None,
    label: str,
    started_at: str,
    price: Price | None,
    reasoning_effort: str | None,
) -> tuple[Path, dict[str, Any]]:
    s = summarize(results, meta)
    model = getattr(settings, f"{settings.llm_provider}_model")
    assumed = (
        f" (가정 단가 입력 {price.input} / 출력 {price.output} USD/100만 토큰)" if price else ""
    )
    lines = [
        "# MCP 외부 클라이언트 평가 (analysis_questions)",
        "",
        f"- 실행: {started_at}" + (f" / {label}" if label else ""),
        f"- 모델: {settings.llm_provider} / {model}, 추론 강도 {reasoning_effort or '기본'}",
        f"- 서버: {url}, tool {len(meta.get('tools', []))}개, "
        f"시스템 프롬프트 = 서버 instructions + ask_data prompt + 오늘 날짜",
        f"- 통과(필요한 정답 사실 수 이상 언급): **{s['pass_rate']}%** ({s['passed']}/{s['total']})"
        " / 완료 기준 80%",
        f"- 정답 사실 언급률(규칙): {s['fact_coverage']}%",
    ]
    if judge_model:
        lines.append(f"- LLM-as-judge ({judge_model}): 근거 충실성 {s['judge_grounded']}%")
    lines += [
        f"- 질문당 tool 호출 평균 {s['tool_calls_avg']}회 (상한 {MAX_TOOL_CALLS}), "
        f"tool 오류 {s['tool_errors']}건, 상한 도달 {s['limit_hits']}건",
        f"- 토큰: 입력 {s['prompt_tokens']:,} / 출력 {s['completion_tokens']:,} "
        f"(추론 {s['reasoning_tokens']:,})",
        f"- 비용{assumed}: 질문 {_usd(s['cost_usd'])} (질문당 {_usd(s['cost_per_question_usd'])}), "
        f"심판 {_usd(s['judge_cost_usd'])}",
        "",
        "| id | 통과 | 상태 | 찾은 사실 | 놓친 사실 | tool 호출 | 오류 | 근거 충실성 "
        "| 토큰 | 비용 | 지연(ms) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        grounded = "-" if r.judge_grounded is None else f"{r.judge_grounded * 100:.0f}%"
        lines.append(
            f"| {r.id} | {'O' if r.passed else 'X'} | {r.status} | {', '.join(r.found) or '-'} "
            f"| {', '.join(r.missing) or '-'} | {len(r.tool_sequence)} | {len(r.tool_errors)} "
            f"| {grounded} | {r.prompt_tokens + r.completion_tokens:,} | {_usd(r.cost_usd)} "
            f"| {r.latency_ms:,} |"
        )
    lines += ["", "## tool 호출 순서와 답변", ""]
    for r in results:
        lines += [
            f"### {r.id} ({'통과' if r.passed else '실패'})",
            "",
            f"질문: {r.question}",
            "",
            "tool: " + (" -> ".join(r.tool_sequence) or "(호출 없음)"),
            "",
        ]
        if r.tool_errors:
            lines += ["tool 오류:", *[f"- {cell(e)}" for e in r.tool_errors], ""]
        if r.error:
            lines += [f"LLM 오류: {cell(r.error)}", ""]
        lines += [f"> {cell(r.answer) or '(답변 없음)'}", ""]
        if r.judge_comment:
            lines += [f"심사: {r.judge_comment}", ""]
        if r.unsupported_claims:
            lines += ["근거와 맞지 않는 주장:", *[f"- {c}" for c in r.unsupported_claims], ""]
    name = f"mcp-analysis-{report.file_safe(model)}" + (f"-{label}" if label else "")
    payload = {
        "kind": "mcp_analysis",
        "model": model,
        "judge_model": judge_model,
        "label": label,
        "started_at": started_at,
        "url": url,
        "reasoning_effort": reasoning_effort,
        "assumed_price": asdict(price) if price else None,
        "meta": meta,
        "summary": s,
        "items": [asdict(r) for r in results],
    }
    return report.write(name, payload, lines), s


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=DEFAULT_URL, help="MCP 엔드포인트 (끝 / 포함)")
    parser.add_argument("--token-file", type=Path, help="Bearer 토큰 파일 (없으면 MCP_EVAL_TOKEN)")
    parser.add_argument("--ids", nargs="*", help="평가할 문항 id")
    parser.add_argument("--label", default="")
    parser.add_argument("--provider", help="LLM_PROVIDER 덮어쓰기")
    parser.add_argument("--model", help="공급자 모델 id 덮어쓰기")
    parser.add_argument(
        "--reasoning-effort", default="high", help="기본: high (내부 diagnose 와 같다)"
    )
    parser.add_argument("--max-calls", type=int, default=MAX_TOOL_CALLS)
    parser.add_argument("--judge", action="store_true", help="LLM-as-judge 채점 (참고 지표)")
    parser.add_argument("--judge-effort", default="low")
    parser.add_argument(
        "--price", nargs=2, type=float, metavar=("IN", "OUT"), help="USD / 100만 토큰 (비용 계산)"
    )
    parser.add_argument("--min-score", type=float, help="통과율(%%)이 이보다 낮으면 종료 코드 1")
    parser.add_argument("--out-dir", type=Path, default=report.REPORTS)
    return parser


def read_token(args: argparse.Namespace) -> str:
    token = (
        args.token_file.read_text(encoding="utf-8").strip()
        if args.token_file
        else os.environ.get("MCP_EVAL_TOKEN", "").strip()
    )
    if not token:
        raise SystemExit("Bearer 토큰이 없습니다. --token-file 이나 MCP_EVAL_TOKEN 을 주세요.")
    return token


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()
    settings.llm_fallback_provider = "none"  # 모델이 섞이면 정확도를 해석할 수 없다
    if args.provider:
        settings.llm_provider = args.provider
    if args.model:
        setattr(settings, f"{settings.llm_provider}_model", args.model)
    report.REPORTS = args.out_dir
    started_at = report.now_kst().isoformat(timespec="seconds")
    price = Price(*args.price) if args.price else None
    items = datasets.select(datasets.load(datasets.ANALYSIS), ids=args.ids)
    if not items:
        print("평가할 문항이 없습니다.", file=sys.stderr)
        return 1
    judge = None
    if args.judge:
        judge = LLMJudge(
            build_llm_client(settings),
            max_tokens=settings.llm_sql_max_tokens,
            reasoning_effort=args.judge_effort,
        )
    results, meta = asyncio.run(
        evaluate(
            items,
            settings,
            url=args.url,
            token=read_token(args),
            judge=judge,
            price=price,
            max_calls=args.max_calls,
            reasoning_effort=args.reasoning_effort,
        )  # fmt: skip
    )
    path, summary = mcp_report(
        results, settings, meta, url=args.url, judge_model=judge.model if judge else None,
        label=args.label, started_at=started_at, price=price,
        reasoning_effort=args.reasoning_effort,
    )  # fmt: skip
    print(f"\n통과율 {summary['pass_rate']}% ({summary['passed']}/{summary['total']}) : {path}")
    if args.min_score is not None and summary["pass_rate"] < args.min_score:
        print(f"기준 {args.min_score}% 미달", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
