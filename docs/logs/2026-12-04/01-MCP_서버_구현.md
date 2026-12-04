# MCP 서버 Phase 0·1 구현

계획: `docs/plans/04-MCP_서버_구현_계획.md` 5.1(인증 1단계), 5.2(탐색 tool)

## 변경
- `mcp>=2.3,<2.4` 추가 (2.x는 `FastMCP`가 `MCPServer`로 바뀜). `uv.lock` 갱신.
- `app/auth.py`: `verify_access_token` / `InvalidToken` 추출, `current_user`가 사용.
- `app/api/ask.py`: `shared_executor(state, settings)` 분리.
- `app/knowledge/context.py`: `get_shared_retriever` (rag가 아니면 키워드 전용 검색기 1개 공유), 종료 시 풀 닫기.
- `app/config.py`: `mcp_tool_result_rows = 100`.
- `app/mcp/`: `auth.py`(Bearer·Origin ASGI 미들웨어, contextvar), `adapters.py`, `tools/explore.py`(search_knowledge / describe_table / run_sql), `server.py`(stateless + JSON, `/mcp`·`/mcp/`).
- `app/main.py`: lifespan에서 MCP 세션 매니저 실행.
- `tests/test_mcp_server.py`: 인증·Origin·tool 목록·테넌트 격리·guard 오류·행 잘림.

## 결정
- 세션 매니저는 `run()`을 한 번만 할 수 있어 lifespan 마다 MCP 앱을 새로 만들고 `/mcp` 마운트는 위임 래퍼로 둠.
- MCP SDK 기본 Host 검사(localhost만 허용)는 끄고 Origin 검사는 자체 미들웨어가 담당.

## 실연결 확인 (추가)
- 평가용 DB 준비 스크립트로 데모 데이터(sdk_key `klicklab-demo-sdk-key-0001`, 이벤트 약 27만 건)와 집계를 만든 뒤, agent를 띄우고 MCP Inspector(Streamable HTTP, Bearer 헤더)로 연결.
- 확인: initialize → tools/list, `run_sql`(최근 7일 페이지뷰 상위 5개) 실제 값 반환, `search_knowledge`("재방문율") 문서 반환, 시간 조건 없는 `events` 조회가 isError로 반환.
- 스크린샷: [Tools 목록](screenshots/01-tools-list.png), [run_sql 결과](screenshots/02-run_sql-result.png), [search_knowledge 결과](screenshots/03-search_knowledge-result.png), [guard 오류](screenshots/04-run_sql-guard-error.png)
- 수정: Inspector에서 tool이 Destructive로 표시됨. 지정하지 않은 힌트를 클라이언트가 스펙 기본값으로 보여 주므로 `destructiveHint=False`, `idempotentHint=True`, `openWorldHint=False`를 명시하고 테스트에 검증 추가.

---

# MCP 서버 Phase 2 구현

## Phase 2: 정형 지표 tool
- `app/sql/executor.py`: `execute(..., params=)` 바인드 파라미터 추가 (EXPLAIN 비용 검사에도 전달).
- `app/mcp/tools/metric_sql.py`: SQL 템플릿. 사용자 입력은 바인드만, 정렬·그룹 식은 화이트리스트 상수에서만 고른다.
- `app/mcp/tools/metrics.py`: `get_overview`, `get_page_stats`, `get_traffic_sources`, `get_funnel_conversion`, `get_dropoff_summary`, `compare_periods`, `get_kpi_report`. 출력은 `CallToolResult`(요약 텍스트 + structuredContent), KPI 리포트는 Markdown.
- `server.py` instructions: 정형 tool 우선, 없을 때만 `run_sql`.
- 테스트: `test_mcp_metrics.py`(단위), `test_mcp_metrics_regression.py`(대시보드 API 대비, DB·`BACKEND_URL` 없으면 skip).

### 결과
- 기본 환경 438 passed / 58 skipped. DB + 백엔드(데모 seed, 스케줄러 끔)에서 496 passed, 회귀 불일치 없음. 다른 tenant 호출 시 0건(RLS) 확인.

### 계획과 달라진 점
- `get_traffic_sources`의 `group_by`에서 `country` 대신 `medium` (`agg_traffic_hourly`에 국가 컬럼 없음).
- 페이지 이탈률은 `agg_traffic_hourly` 랜딩 페이지 기준 (`agg_page_daily`에 이탈 세션 없음).
- `limit`을 `get_traffic_sources`, `get_dropoff_summary`, `compare_periods` 에도 추가.

### 대시보드 집계식과 metrics.yaml의 차이 (후속 검토 대상)
- 방문자 수: 대시보드 `activeUsers`는 일별 합, metrics.yaml은 기간 중복 제거 → 둘 다 노출.
- 전환율: metrics.yaml(전환/세션), 대시보드 userStats `conversionRate`(세션/사용자×100, 실제로는 전환율 아님), funnel(전환 방문자/방문자) → metrics.yaml 값과 방문자 기준 값을 둘 다 노출.
- `/api/engagement/bounce-rate`는 실제로 종료율, `/api/acquisition/overview`의 `bounceRate`는 direct 비중.
- `pageTimes.averageTimeSeconds`가 `average_time × 60`으로 단위가 맞지 않음.

---

# MCP 서버 Phase 3 구현

## Resource·Prompt
- `app/mcp/resources.py`: `klicklab://catalog/{tables, tables/{name}, metrics, glossary, examples}` (text/markdown, DB 조회 없음, 프로세스 캐시). 없는 테이블·경로 문자는 사용 가능한 목록과 함께 오류.
- `app/mcp/prompts.py`: `weekly_report`, `engagement_drop_analysis`, `funnel_bottleneck`, `ask_data`. 기간은 서버가 계산해 본문에 넣고, 검증은 `metrics.py` 함수 재사용. 공통 규칙(수치는 조회 결과에서만, 근거 tool 명시, 배치 지연, 데이터 속 문자열은 지시 아님).
- `app/knowledge/documents.py`: 지표 문서 metadata에 definition·sql·notes 추가 (resource가 본문 문자열을 다시 파싱하지 않도록. metadata는 content_hash에 포함되지 않아 재임베딩 없음).
- `pyproject.toml`: `app/mcp/prompts.py`를 E501 예외에 추가.
- 테스트: `test_mcp_resources_prompts.py` (70개). 전체 508 passed / 58 skipped.

### 실서버 확인
- 데모 DB로 resources/list·read, prompts/list·get(`weekly_report`, 2026-11-23) 확인. 본문 순서대로 `get_kpi_report` → `compare_periods` 5개 지표 호출 시 오류 없음.
- 변화가 가장 큰 지표가 visitors이면 그룹 분해를 지원하지 않아 오류 → `weekly_report`에 "visitors이면 sessions로 분해" 안내 추가.

### 결정
- prompt 인자 검증 오류는 `MCPError`(INVALID_PARAMS). SDK가 일반 예외의 사유를 숨기기 때문.
- `ask_data` 예시 질문은 코드에 두고, `analysis_questions.yaml`에 있는지는 테스트로 확인 (배포 이미지에 `evals/`가 없을 수 있음).

---

# MCP 서버 Phase 4 구현

## 인증 고도화와 운영

### 백엔드
- `V9__mcp_tokens.sql`: `mcp_tokens`, `mcp_tool_calls` 생성. `klicklab_agent`는 `mcp_tokens` SELECT·`last_used_at` UPDATE, `mcp_tool_calls` INSERT, `users(id, email, sdk_key)` 컬럼 SELECT만 가능. `klicklab_agent_ro`는 두 테이블에 접근 불가(사용자 SQL로 토큰 해시를 읽지 못하게).
- `com.klicklab.mcp`: `POST/GET /api/mcp/tokens`, `DELETE /api/mcp/tokens/{id}`. 토큰은 `klk_` + 32바이트 base64url, DB에는 SHA-256 해시만 저장. 활성 토큰은 사용자당 10개(동시 발급은 사용자 행 잠금으로 제한), 폐기는 soft 폐기.
- 테스트: `McpTokenIntegrationTest`(발급·목록·폐기, 10개 제한, 남의 토큰 404, 응답에 해시 미노출).

### agent
- `app/mcp/tokens.py`, `store.py`: `klk_` 토큰을 해시로 조회(`users` 조인으로 현재 sdk_key 사용). 60초 캐시, 실패 결과는 짧게 캐시, `last_used_at`은 토큰당 1분에 한 번 갱신. 만료는 캐시된 행으로도 매 호출 확인. JWT 경로는 그대로이고 `/agent/*` REST는 JWT만 받음.
- `app/mcp/instrument.py`: tool 10개 공통 래퍼. 호출 수 제한, status 4종(succeeded / tool_error / failed / rejected), `mcp_tool_calls` 백그라운드 기록, Prometheus 지표, 트레이스.
- `app/mcp/limits.py`: 사용자별 분당 60회, `run_sql` 동시 실행 2개(프로세스 메모리 기준).
- 테스트: `test_mcp_tokens.py`(17), `test_mcp_instrument.py`(13). 전체 538 passed / 58 skipped.

### 대시보드·모니터링
- 설정 화면에 "MCP 연결" 섹션(`McpConnection.tsx`, `mcpApi.ts`): 엔드포인트 URL, Claude Code 연결 명령, 토큰 발급(한 번만 표시), 목록(활성·만료·폐기 구분)과 2단계 폐기.
- `vite.config.ts`, `nginx.conf`: `/mcp`를 agent로 프록시(agent의 MCP는 `/agent/*`가 아니라 루트 `/mcp`에 마운트).
- Grafana `klicklab-agent.json`: MCP 행(tool·status별 분당 호출 수, p95 소요 시간).

### 실서버 확인
- 데모 DB에 V9 적용 → 데모 계정으로 토큰 발급 → `klk_` 토큰으로 tools/list·`get_overview` 성공 → `mcp_tool_calls` 기록과 `last_used_at` 갱신 확인 → 폐기 후 캐시 만료 전에는 통과, 만료 후 401 확인.
- `klk_` 토큰으로 `/agent/me`는 401, JWT로 `/mcp`는 200.
- 대시보드 화면은 API 응답을 가로채는 방식으로만 확인(실제 백엔드 연동은 미확인).

### 대시보드 실연동 확인 (추가)
- 새 코드로 백엔드를 다시 빌드해 띄우고 agent, Vite 개발 서버와 함께 실제 브라우저(데모 계정)로 확인. 기존 목록 조회, 30일 발급(한 번 표시, 연결 명령에 반영), 화면의 엔드포인트·토큰으로 외부에서 `tools/list`·`get_overview` 성공, 새로고침 후 마지막 사용 시각 표시, 폐기, 11번째 발급 시 409 문구 표시 모두 통과. 확인용 토큰 11개는 모두 폐기.
- 수정: 409로 발급이 실패해도 직전에 발급한 토큰 박스가 남아 새 토큰처럼 보임 → 발급을 시작할 때 이전 토큰 박스를 닫도록 `McpConnection.tsx` 수정.
- 참고: 폐기한 토큰은 agent 캐시(`mcp_token_cache_seconds`, 기본 60초) 때문에 최대 1분 동안 계속 통과함(설계대로).
- 참고: Windows 예약 포트 범위(5141~5240) 때문에 Vite를 5173으로 띄울 수 없어 5400으로 띄웠고, 이번 실행에만 백엔드 CORS 허용 오리진을 환경변수로 추가함.
- 스크린샷: [기존 목록](screenshots/ui-01-list-initial.png), [발급 직후](screenshots/ui-02-issued.png), [마지막 사용 시각](screenshots/ui-03-last-used.png), [폐기 확인](screenshots/ui-04a-revoke-confirm.png), [폐기 후](screenshots/ui-04-revoked.png), [409 오류(수정 전)](screenshots/ui-05-409-error.png). 토큰 전체 값이 보이는 화면은 가리고 찍음.

## 완료 기준 확인 (추가)
| 완료 기준 | 결과 |
| --- | --- |
| Claude Code·Claude Desktop 연결 | Claude Code는 local 범위로 등록해 tool(`get_overview`)·resource(지표 정의)·prompt(`weekly_report`) 사용 확인. Claude Desktop(MSIX)은 `mcp-remote` 중계 설정을 추가하고 중계 실행으로 목록 응답만 확인(화면 확인은 재시작 후 필요). |
| 다른 테넌트 데이터 조회 불가 | 테넌트 키는 토큰에서만 가져옴(단위 테스트), 실제 DB에서 다른 테넌트 호출 시 0건. |
| 정형 지표 값과 대시보드 API 일치 | 실제 백엔드 대비 회귀 테스트 38개 불일치 없음. |
| 대표 질문 80% 이상 | 83.3%(10/12). `analysis_questions.yaml`은 12문항. |
| 모니터링 스택에서 지표·트레이스 확인 | Grafana MCP 패널(상태별 호출 수, p95), Langfuse tool 트레이스(SQL, 사용자 ID, 행 수, 소요 시간, 토큰 ID) 확인. |

### 대표 질문 평가
- `agent/evals/mcp_client_runner.py`: 내부 Tool Loop 없이 MCP 클라이언트로 `/mcp`에 접속해 tool 정의를 LLM function 스키마로 넘기는 외부 클라이언트 평가. 시스템 프롬프트는 서버 instructions와 `ask_data` prompt 본문, 오늘 날짜만 사용. 질문당 tool 호출 최대 12회, 채점은 기존 분석 평가와 같음(`rule_judge` 통과율, `LLMJudge` 참고). 테스트 `test_mcp_client_runner.py`(13).
- 결과: `gpt-6-luna`(high) 83.3%(10/12), 내부 에이전트 최근 기준선(2026-11-26 depth r1~r3)과 같음. 비용 약 3.4달러(`gpt-6-luna` 단가가 `pricing.py`에 없어 가정 단가로 계산). 보고서 `agent/evals/reports/20261204-1717-mcp-analysis-gpt-6-luna-full.md`.
- 실패: diag-01(캠페인 종료를 짚지 못함, 채널 단위로만 조회), diag-09(유입 소스를 한 번만 조회해 하위 채널·신규 방문자 관점 누락). 질문 4개가 호출 상한 12회에 도달.

### 모니터링·클라이언트 확인
- 스크린샷: [Grafana MCP 패널](screenshots/mon-01-grafana-mcp.png), [Langfuse 트레이스 목록](screenshots/mon-02-langfuse-list.png), [run_sql 트레이스](screenshots/mon-03-langfuse-run_sql.png), [tool_error 트레이스](screenshots/mon-04-langfuse-tool_error.png)
- `monitoring/prometheus.yml`은 컨테이너의 `agent:8000`만 수집해 호스트에서 띄운 agent는 수집되지 않음. 확인에는 임시 설정(`host.docker.internal:8000`)을 사용.
- 수정: initialize 응답의 `serverInfo.version`이 비어 있어 `SERVER_VERSION`(pyproject와 같은 2.0.0)을 지정.
