# KlickLab MCP 서버

에이전트가 `/mcp`에서 MCP 서버(Streamable HTTP)를 제공합니다. 모든 조회는 읽기 전용이며, 분석 에이전트와 같은 경로(읽기 전용 DB 롤, RLS, SQL guard, 실행 시간 제한)를 거쳐 토큰 소유자 사이트의 데이터만 보입니다. 연결 방법은 [README](../README.md#9-mcp-서버-연결)를 참고합니다.

## 엔드포인트

| 실행 방식 | 주소 |
| --- | --- |
| 로컬 개발 (프론트엔드 개발 서버) | `http://localhost:5173/mcp` |
| Docker Compose | `http://localhost:8080/mcp` |
| 에이전트 직접 | `http://localhost:8000/mcp` |

## 토큰

- 대시보드 **설정 → MCP 연결**에서 이름과 만료 기간(7·30·90·365일)을 정해 발급합니다.
- 토큰은 `klk_`로 시작하고 발급 직후 한 번만 보입니다. DB(`mcp_tokens`)에는 해시만 저장합니다.
- 활성 토큰은 사용자당 10개까지입니다.
- 대시보드 access token도 쓸 수 있지만 수명이 짧아 클라이언트 설정에는 맞지 않습니다.

## 제공 기능

| 종류 | 이름 | 내용 |
| --- | --- | --- |
| 탐색 tool | `search_knowledge`, `describe_table`, `run_sql` | 지표 정의·용어·예시 검색, 테이블 구조와 샘플, 읽기 전용 SQL |
| 정형 지표 tool | `get_overview`, `get_page_stats`, `get_traffic_sources`, `get_funnel_conversion`, `get_dropoff_summary`, `compare_periods`, `get_kpi_report` | 개요, 페이지 지표, 유입 경로, 퍼널, 이탈, 기간 비교, KPI 리포트. 값은 대시보드 API와 같습니다 |
| Resource | `klicklab://catalog/tables`, `tables/{name}`, `metrics`, `glossary`, `examples` | 테이블·지표·용어·예시 카탈로그(Markdown) |
| Prompt | `weekly_report`, `engagement_drop_analysis`, `funnel_bottleneck`, `ask_data` | 분석 시나리오별 tool 호출 순서와 기간을 채운 템플릿 |

## 제한

| 항목 | 기본값 | 설정 (`agent/.env`) |
| --- | --- | --- |
| 사용자별 호출 수 | 분당 60회 | `MCP_RATE_LIMIT_PER_MINUTE` |
| 사용자별 `run_sql` 동시 실행 | 2개 | `MCP_RUN_SQL_CONCURRENCY` |
| `run_sql` 결과 행 수 | 100행 | `MCP_TOOL_RESULT_ROWS` |
| 토큰 검증 캐시 (폐기 반영까지 최대 시간) | 60초 | `MCP_TOKEN_CACHE_SECONDS` |

호출 수 제한은 에이전트 프로세스마다 따로 셉니다.

## 기록과 관측

- 모든 tool 호출은 `mcp_tool_calls` 테이블에 사용자, 토큰, 입력, 상태, 행 수, 소요 시간과 함께 남습니다.
- 상태: `succeeded`, `tool_error`(guard 거절·입력 오류), `failed`(서버 오류), `rejected`(호출 수 제한).
- Prometheus: `mcp_tool_calls_total{tool,status}`, `mcp_tool_duration_seconds{tool}`. Grafana **KlickLab 에이전트** 대시보드의 MCP 행에 패널이 있습니다.
- Langfuse: `mcp.<tool 이름>` 트레이스에 SQL, 사용자 ID, 상태, 행 수, 소요 시간, 토큰 ID가 남습니다.
- `monitoring/prometheus.yml`은 컨테이너의 `agent:8000`을 수집합니다. 에이전트를 호스트에서 직접 실행 중이면 대상을 `host.docker.internal:8000`으로 바꿉니다.

## 평가

외부 클라이언트가 MCP tool만으로 분석 질문(`agent/evals/datasets/analysis_questions.yaml`)에 답하는지 측정합니다. 내부 에이전트 루프 없이 MCP로 받은 tool 정의를 그대로 LLM에 넘깁니다.

```bash
cd agent
uv run python -m evals.mcp_client_runner --url http://localhost:8000/mcp/ --token-file <토큰 파일> --judge
```

결과는 `agent/evals/reports/`에 Markdown(요약)과 JSON(원본, git 추적 제외)으로 남습니다.
