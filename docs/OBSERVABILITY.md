# KlickLab 관측: Langfuse와 Prometheus

## Langfuse (에이전트 실행 추적)

에이전트 실행 하나가 트레이스 하나입니다. 트레이스 id는 `agent_runs.id`와 같아서 실행 기록과 1:1로 찾을 수 있습니다.

- 난이도 분류와 매 단계의 LLM 호출은 generation(입력 메시지, 응답, 토큰, 비용, 폴백 여부)으로, 도구 호출은 span(SQL, 결과, 오류)으로 남습니다.
- 점수: 사용자 피드백(`user_feedback`: 1 / -1). 평가 러너(`evals.run_eval`)는 `eval` 환경으로 보내며 `execution_match`, `analysis_pass`, `fact_coverage`, `judge_grounded`, `safety_pass`를 답니다.
- 에이전트 `.env`에 `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`를 넣으면 켜지고, 비우면 꺼집니다. 전송은 백그라운드로 처리되어 Langfuse가 느리거나 꺼져 있어도 답변은 지연되지 않습니다.
- MCP tool 호출은 `mcp.<tool 이름>` 트레이스로 남습니다.
- 비용은 `app/llm/pricing.py`의 단가로 계산해 `agent_runs.cost_usd`에도 저장합니다. 기본 단가는 gpt-oss-120b와 로컬 모델(0)뿐이라, 기본 공급자인 gpt-6-luna는 `LLM_PRICES`로 단가를 지정하기 전까지 비용이 비어 있습니다.

## Prometheus (`GET /metrics`)

| 메트릭 | 레이블 | 내용 |
| --- | --- | --- |
| `agent_runs_total`, `agent_run_duration_seconds` | status, difficulty | 실행 수, 실행 시간 |
| `agent_runs_in_progress` | | 진행 중인 실행 수 |
| `agent_llm_calls_total`, `agent_llm_call_duration_seconds` | model, fallback | LLM 호출 수, 시간 |
| `agent_llm_tokens_total`, `agent_llm_cost_usd_total` | model, type | 토큰, 비용 |
| `agent_llm_errors_total`, `agent_fallback_runs_total` | status, model | 공급자 오류, 폴백 실행 |
| `agent_tool_calls_total`, `agent_tool_duration_seconds` | tool, outcome | 도구 호출 |
| `agent_feedback_total` | value | 피드백 |
| `mcp_tool_calls_total`, `mcp_tool_duration_seconds` | tool, status | MCP tool 호출 |
| `http_requests_total`, `http_request_duration_seconds` | method, path, status | HTTP (SSE는 응답 시작까지) |

```yaml
# prometheus.yml 일부
scrape_configs:
  - job_name: klicklab-agent
    static_configs: [{ targets: ["localhost:8000"] }]
  - job_name: klicklab-backend
    static_configs: [{ targets: ["localhost:9091"] }]
```

## Grafana + Prometheus (선택)

```bash
docker compose --profile monitoring up -d
```

기본 `docker compose up`에는 포함되지 않습니다. Prometheus가 에이전트(`/metrics`)와 백엔드(`:9091/metrics`)를 15초마다 수집하고(`monitoring/prometheus.yml`), Grafana에는 **KlickLab / KlickLab 에이전트** 대시보드가 미리 들어 있습니다(`monitoring/grafana/`). 패널은 실행 수·실행 시간(p50/p95)·진행 중 실행·누적 비용, LLM 호출·토큰·시간·오류·폴백·모델별 비용, 도구 호출·시간, 피드백, 에이전트·백엔드 HTTP, MCP tool 호출 수·p95입니다. 백엔드는 Spring 기본 설정이 히스토그램을 내보내지 않아 평균 응답 시간만 보여 줍니다.

`/metrics`에는 질문, `sdk_key`, 사용자 정보가 들어가지 않지만 인증이 없으므로 외부에 공개되는 환경에서는 프록시에서 막거나 `METRICS_ENABLED=false`로 끕니다. 프론트엔드 nginx는 `/agent/`와 `/mcp` 경로만 넘기므로 대시보드를 통해서는 접근되지 않습니다.
