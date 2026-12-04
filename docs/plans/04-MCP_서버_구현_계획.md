# KlickLab MCP 서버 구현 계획

- 작성일: 2026-12-04

## 1. 목표

KlickLab의 클릭스트림 데이터를 **MCP(Model Context Protocol) 서버**로 노출해서, Claude Desktop·Claude Code 같은 외부 MCP 클라이언트가 대시보드를 거치지 않고 직접 데이터를 조회·분석할 수 있게 한다.

> (Claude Desktop에서) "지난주 대비 이번 주 이탈률이 오른 페이지를 찾아서 원인을 정리해 줘."
> → 클라이언트 LLM이 KlickLab MCP tool로 지표 정의를 확인하고, 정형 지표를 조회하고, 필요하면 SQL을 실행한다.

| 우선순위 | 기능 | MCP 구성 요소 | 단계 |
| --- | --- | --- | --- |
| 1 | 스키마·지식 검색, 읽기 전용 SQL 실행 | Tool | Phase 1 |
| 2 | 자주 쓰는 지표 조회 (개요, 퍼널, 이탈, KPI 리포트) | Tool | Phase 2 |
| 3 | 테이블·지표·용어 카탈로그 | Resource | Phase 3 |
| 4 | 분석 시나리오 템플릿 | Prompt | Phase 3 |
| 5 | 기존 에이전트 위임 (`ask_klicklab`) | Tool (선택) | Phase 5 |

범위 밖: 데이터 쓰기·설정 변경 tool(전환 이벤트, 규칙, 도메인 변경 등), 에이전트가 MCP 클라이언트가 되어 외부 서비스를 호출하는 기능, stdio 배포.

## 2. 현재 상태와 재사용 지점

`agent/` 서비스에 MCP 서버에 필요한 요소가 대부분 갖춰져 있다. 새로 작성하는 부분은 MCP 프로토콜 계층과 정형 지표 tool에 한정한다.

| 기존 요소 | 위치 | MCP에서의 활용 |
| --- | --- | --- |
| JWT 검증, `sdk_key` 클레임 추출 | `app/auth.py` | MCP 요청 인증에 그대로 사용 |
| 테넌트 토큰 기반 RLS, READ ONLY 트랜잭션, statement_timeout | `app/sql/executor.py` | 모든 SQL tool의 실행 경로 |
| SQL guard (허용 테이블, `events` 시간 조건, LIMIT 강제) | `app/sql/guard.py` | `run_sql` tool 검증 |
| `describe_table`, `run_sql`, `search_knowledge` 도구 | `app/agent/tools/` | MCP tool로 감싸서 노출 |
| 카탈로그 (tables, metrics, glossary, examples) | `app/knowledge/catalog/*.yaml` | Resource, 정형 tool의 SQL 근거 |
| 트레이싱, Prometheus 지표 | `app/tracing.py`, `app/metrics.py` | tool 호출 관측 |
| 분석 질문 데이터셋 | `evals/datasets/analysis_questions.yaml` | Prompt 템플릿 소재, 평가 |

현재 도구 handler는 Tool Loop의 `RunState`(실행 예산, 캐시, step 목록)에 의존한다. MCP에서는 클라이언트가 루프를 돌리므로, 예산·step 관리 없이 `sdk_key`만 받는 얇은 어댑터를 둔다.

## 3. 아키텍처

```
MCP 클라이언트 (Claude Desktop / Claude Code / 기타)
        │  Streamable HTTP, Authorization: Bearer <access token>
        ▼
agent (FastAPI)
 ├─ /ask, /runs ...        (기존 에이전트 API)
 └─ /mcp                   (신규: MCP 서버 마운트)
      ├─ auth: current_user → sdk_key
      ├─ tools ──► adapters ──► SQLExecutor (RLS) ──► PostgreSQL
      │                    └──► KnowledgeContext (RAG)
      ├─ resources ──► catalog/*.yaml
      └─ prompts
```

- 별도 서비스를 만들지 않고 기존 FastAPI 앱에 MCP Python SDK(`mcp`, FastMCP)의 Streamable HTTP 앱을 `/mcp`로 마운트한다. Docker·배포 구성이 바뀌지 않는다.
- 정형 지표 tool은 백엔드 REST API를 프록시하지 않고, `metrics.yaml`의 집계식을 기반으로 한 **SQL 템플릿을 executor로 실행**한다. 그래야 agent → backend 의존성이 생기지 않고, 모든 조회가 같은 RLS 경로를 통과한다.

## 4. 디렉토리 구조

```
agent/app/mcp/
├── __init__.py
├── server.py          # FastMCP 인스턴스 생성, tool·resource·prompt 등록, FastAPI 마운트
├── auth.py            # MCP 요청 컨텍스트에서 Bearer 토큰 → AuthUser
├── adapters.py        # 기존 도구 handler를 RunState 없이 호출하는 어댑터
├── tools/
│   ├── explore.py     # describe_table, search_knowledge, run_sql
│   └── metrics.py     # get_overview, get_funnel_conversion, get_dropoff_summary, ...
├── resources.py       # klicklab://catalog/* 등록
└── prompts.py         # 분석 시나리오 템플릿
agent/tests/test_mcp_*.py
```

## 5. 세부 설계

### 5.1 전송 방식과 인증

- 전송: Streamable HTTP (stateless 모드). 세션 상태를 서버에 두지 않아서 기존 수평 확장 구조와 충돌하지 않는다.
- 인증 1단계: 기존 access token을 `Authorization: Bearer` 헤더로 받는다. 검증은 `app/auth.py`의 로직을 재사용하고, 꺼낸 `sdk_key`를 tool 컨텍스트에 넣는다. tool 인자로는 `sdk_key`를 절대 받지 않는다.
- 인증 2단계 (Phase 4): access token은 수명이 15분(재발급 시 150분)이라 MCP 클라이언트 설정에 넣어 두기 어렵다. **MCP 전용 장기 토큰(개인 액세스 토큰)**을 도입한다.
  - 백엔드에 토큰 발급·목록·폐기 API를 추가한다. 토큰은 `klk_` 접두사를 붙인 무작위 문자열이며, 발급할 때 한 번만 보여 준다.
  - DB(`mcp_tokens`)에는 토큰의 해시, user_id, sdk_key, scope(`mcp:read`), 이름, 만료일, 마지막 사용 시각, 폐기 시각만 저장한다.
  - JWT로 발급하면 서명 검증만으로 통과되어 폐기할 수 없으므로, agent는 요청마다 해시로 DB를 조회해 유효성을 확인한다. 조회 결과는 짧게(예: 60초) 캐시한다.
  - agent는 `klk_` 접두사 여부로 장기 토큰과 기존 access token(JWT)을 구분하고, 두 방식을 모두 받는다.
- OAuth 2.1은 claude.ai 커스텀 커넥터처럼 고정 헤더를 넣을 수 없는 클라이언트를 지원해야 할 때 추가한다. 장기 토큰의 검증·폐기 로직은 OAuth 도입 이후에도 그대로 사용한다.
- CORS: 브라우저 클라이언트를 고려해 기존 `cors_allowed_origins` 설정을 `/mcp`에도 적용한다. `Origin` 헤더 검증으로 DNS rebinding을 막는다.

### 5.2 탐색 tool (Phase 1)

| tool | 입력 | 출력 | 재사용 |
| --- | --- | --- | --- |
| `search_knowledge` | `query` | 관련 테이블·지표·용어·예시 문서 | `search_knowledge.py` |
| `describe_table` | `table` | 컬럼, 타입, 설명, 샘플 행 | `describe_table.py` |
| `run_sql` | `sql` | 컬럼, 행(최대 N행), `limitApplied`, 실행 시간 | `run_sql.py`, guard, executor |

- tool 설명(description)에 "먼저 `search_knowledge`로 지표 정의를 확인하라", "`events` 테이블은 시간 조건이 필수다" 같은 사용 규칙을 적어서, 클라이언트 LLM이 내부 에이전트 프롬프트와 같은 순서로 탐색하게 한다.
- `run_sql` 결과는 클라이언트 컨텍스트를 고려해 모델에게 보여 주는 행 수를 제한한다(기본 100행). 잘린 경우 그 사실과 전체 행 수를 함께 돌려준다.
- guard·executor 오류는 MCP 오류가 아니라 `isError: true`인 tool 결과로 돌려준다. 내부 Tool Loop와 마찬가지로 클라이언트 LLM이 오류 메시지를 보고 SQL을 고칠 수 있게 하기 위해서다.
- 모든 tool에 `readOnlyHint: true` annotation을 붙인다.

### 5.3 정형 지표 tool (Phase 2)

자주 묻는 질문은 SQL 생성 없이 조회하게 해서 정확도를 높이고 토큰 사용량을 줄인다.

| tool | 주요 입력 | 근거 테이블 |
| --- | --- | --- |
| `get_overview` | `start_date`, `end_date` | `agg_daily_users`, `agg_traffic_hourly`, `daily_metrics` |
| `get_page_stats` | 기간, `sort_by`(views / bounce_rate / exit_rate / avg_time), `limit` | `agg_page_daily` |
| `get_traffic_sources` | 기간, `group_by`(channel / campaign / country) | `agg_traffic_hourly` |
| `get_funnel_conversion` | 기간, `steps`(페이지 경로 목록) | `agg_funnel_links_daily`, `conversion_events` |
| `get_dropoff_summary` | 기간, `limit` | `agg_sankey_paths_daily`, `agg_page_daily` |
| `compare_periods` | `metric`, 기준 기간, 비교 기간, `group_by` | 지표별 |
| `get_kpi_report` | 기간 | 위 tool 조합, Markdown 반환 |

- 각 tool의 SQL은 `metrics.yaml`의 `sql`과 백엔드 RollupService·Controller의 집계식을 기준으로 작성하고, 계산식 출처를 코드 주석에 남긴다.
- 집계 정의는 이미 백엔드 SQL과 `metrics.yaml` 두 곳에 있고, 정형 tool이 추가되면 세 곳이 된다. 현재 tool 수(7개)에서는 관리 부담이 작으므로 agent에 SQL 템플릿을 둔다. 지표 정의를 수정할 때 세 곳을 함께 고치는 일이 반복되면 백엔드에 공통 집계 계층을 두는 방안을 다시 검토한다.
- 날짜 입력은 `YYYY-MM-DD`, 기간은 최대 366일로 제한한다. 타임존은 executor의 `TIMEZONE`을 따른다.
- 출력 형식은 tool마다 `structuredContent`(JSON)와 사람이 읽을 요약 텍스트를 함께 제공한다.
- 같은 질문에 대해 대시보드 API 값과 일치하는지 회귀 테스트로 확인한다(5.6 참고).

### 5.4 Resource (Phase 3)

| URI | 내용 |
| --- | --- |
| `klicklab://catalog/tables` | 허용 테이블 목록과 설명 (`tables.yaml`) |
| `klicklab://catalog/tables/{name}` | 테이블 하나의 컬럼 정의 |
| `klicklab://catalog/metrics` | 지표 정의와 계산식 (`metrics.yaml`) |
| `klicklab://catalog/glossary` | 용어 사전 (`glossary.yaml`) |
| `klicklab://catalog/examples` | 질문·SQL 예시 (`examples.yaml`) |

- 카탈로그는 테넌트 데이터를 담지 않으므로 인증된 사용자 누구에게나 같은 내용을 준다.
- YAML 원문 대신 클라이언트 LLM이 읽기 좋은 Markdown으로 변환해서 제공한다.

### 5.5 Prompt (Phase 3)

| prompt | 인자 | 흐름 |
| --- | --- | --- |
| `weekly_report` | `week_start` | `get_kpi_report` → `compare_periods`(전주 대비) → 요약 |
| `engagement_drop_analysis` | 기준 기간, 비교 기간 | `get_page_stats` → 하락 페이지 선정 → `run_sql`로 유입·기기별 분해 → 가설과 근거 |
| `funnel_bottleneck` | 기간, 퍼널 단계 | `get_funnel_conversion` → 최대 이탈 단계 → `get_dropoff_summary` |
| `ask_data` | `question` | 탐색 tool 사용 순서와 규칙을 안내하는 일반 템플릿 |

- 프롬프트 문구는 `app/agent/prompts.py`의 분석 지침과 `analysis_questions.yaml`의 대표 질문을 재사용한다.

### 5.6 관측과 제한

- tool 호출마다 `mcp_tool_calls_total{tool, status}`, `mcp_tool_duration_seconds{tool}` 지표를 남긴다.
- 트레이스에 tool 이름, 사용자 ID, 실행 SQL, 행 수, 소요 시간을 기록한다.
- tool 호출 기록은 별도 테이블 `mcp_tool_calls`에 저장한다. `agent_runs`는 질문 하나에 답변 하나가 대응하는 실행 단위(`question NOT NULL`, 토큰·비용·피드백 컬럼)로 설계되어 있지만, MCP 호출에는 질문 텍스트와 서버 쪽 토큰 비용이 없고 stateless 모드에서는 호출을 묶을 기준도 없기 때문이다.

  ```sql
  CREATE TABLE mcp_tool_calls (
      id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
      user_id     UUID        NOT NULL,
      sdk_key     VARCHAR(64) NOT NULL,
      token_id    BIGINT,              -- 장기 토큰으로 호출한 경우 mcp_tokens.id
      tool        VARCHAR(50) NOT NULL,
      input       JSONB       NOT NULL,
      status      VARCHAR(20) NOT NULL, -- succeeded / tool_error / failed / rejected
      error       TEXT,
      row_count   INTEGER,
      duration_ms INTEGER,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
  );
  ```

- 예외로 Phase 5의 `ask_klicklab`은 실제 에이전트 실행이므로 `agent_runs`에 저장하고, `source` 컬럼(`web` / `mcp`)을 추가해 구분한다.
- 사용자별 호출 수 제한(예: 분당 60회)과 `run_sql` 동시 실행 수 제한을 둔다. statement_timeout은 기존 값(5초)을 유지한다.

## 6. 구현 단계

### Phase 0. 준비

- 작업 로그: [01-MCP_서버_구현](../logs/2026-12-04/01-MCP_서버_구현.md)
- `mcp` 패키지를 의존성에 추가하고, FastAPI 마운트와 lifespan 통합(세션 매니저 실행)을 검증한다.
- `app.state.executor`, 지식 컨텍스트가 지연 생성되는 현재 구조에서, MCP 요청도 같은 인스턴스를 공유하도록 생성 경로를 정리한다.

### Phase 1. 탐색 tool

- 작업 로그: [01-MCP_서버_구현](../logs/2026-12-04/01-MCP_서버_구현.md)
- `app/mcp/auth.py`, `adapters.py`, `tools/explore.py` 구현.
- MCP Inspector와 Claude Code(`claude mcp add --transport http`)로 연결을 확인한다.
- 테스트: 인증 실패, 다른 테넌트 데이터 접근 불가(RLS), guard 위반 SQL이 `isError` 결과로 돌아오는지 확인한다.

### Phase 2. 정형 지표 tool

- 작업 로그: [01-MCP_서버_구현](../logs/2026-12-04/01-MCP_서버_구현.md)
- `tools/metrics.py`의 7개 tool 구현.
- 테스트: seed 데이터 기준으로 대시보드 API 응답과 값이 일치하는지 비교한다.

### Phase 3. Resource와 Prompt

- 작업 로그: [01-MCP_서버_구현](../logs/2026-12-04/01-MCP_서버_구현.md)
- `resources.py`, `prompts.py` 구현.
- Claude Desktop에서 prompt를 선택해 `weekly_report`가 끝까지 수행되는지 확인한다.

### Phase 4. 인증 고도화와 운영

- 작업 로그: [01-MCP_서버_구현](../logs/2026-12-04/01-MCP_서버_구현.md)
- 백엔드: `mcp_tokens` 마이그레이션, 토큰 발급·목록·폐기 API를 구현한다.
- agent: 장기 토큰 검증(해시 조회, 캐시, 마지막 사용 시각 갱신)과 `mcp_tool_calls` 기록을 구현한다.
- 대시보드 설정 화면에 MCP 연결 안내(엔드포인트 URL, 토큰 발급·폐기)를 추가한다.
- 호출 수 제한, 관측 지표, Grafana 패널을 추가한다.
- 테스트: 폐기·만료된 토큰이 캐시 만료 이후 거부되는지 확인한다.

### Phase 5. (선택) `ask_klicklab` 위임 tool

- 기존 `/ask` 에이전트 루프를 호출하고, 최종 답변과 근거 SQL을 돌려준다. 실행 시간이 길어서 MCP progress 알림으로 단계 진행 상황을 전달한다.
- LLM이 이중으로 호출되어 비용이 늘어나므로 설정값(`mcp_enable_ask`)으로 켜고 끌 수 있게 한다.
- 실행 기록은 `agent_runs`에 `source = 'mcp'`로 저장한다(5.6 참고).

## 7. 리스크와 대응

| 리스크 | 대응 |
| --- | --- |
| 클라이언트 LLM이 부정확한 SQL을 반복 실행해 DB 부하 증가 | statement_timeout, LIMIT 강제, 사용자별 호출 수 제한, 정형 tool 우선 사용 안내 |
| tool 결과가 커서 클라이언트 컨텍스트 낭비 | 모델 표시 행 수 제한, 요약 텍스트 제공, 수치 반올림 |
| 장기 토큰 유출 시 데이터 노출 | 읽기 전용 scope, 해시만 저장, 만료일 필수, 폐기 API, 마지막 사용 시각 표시 |
| 프롬프트 인젝션 (이벤트 데이터 안의 문자열이 지시처럼 읽힘) | 쓰기 tool을 제공하지 않으므로 피해 범위가 조회로 한정된다. tool 결과에 데이터 출처를 명시한다 |
| 정형 tool과 대시보드의 값 불일치 | 계산식 출처 주석, 대시보드 API 대비 회귀 테스트 |
| MCP 스펙·SDK 변경 | SDK 버전 고정, `app/mcp/`에 프로토콜 의존 코드를 격리 |

## 8. 완료 기준

- Claude Code와 Claude Desktop에서 `/mcp` 엔드포인트에 연결하고, 탐색 tool·정형 tool·resource·prompt를 모두 사용할 수 있다.
- 다른 테넌트의 데이터는 어떤 tool로도 조회되지 않는다(테스트로 보장).
- 정형 지표 tool의 값이 seed 데이터 기준으로 대시보드 API와 일치한다.
- `analysis_questions.yaml`의 대표 질문 중 80% 이상을 외부 클라이언트가 MCP tool만으로 답할 수 있다.
- tool 호출 지표와 트레이스가 기존 모니터링 스택에서 확인된다.

## 9. 결정 사항

| 항목 | 결정 | 다시 검토할 조건 | 근거 |
| --- | --- | --- | --- |
| 2단계 인증 | MCP 전용 장기 토큰 (해시 저장, 폐기 가능) | claude.ai 커스텀 커넥터처럼 OAuth가 필요한 클라이언트를 지원할 때 OAuth 2.1 추가 | 5.1 |
| MCP 호출 기록 | 별도 테이블 `mcp_tool_calls`. `ask_klicklab`만 `agent_runs`에 `source = 'mcp'`로 저장 | 실행 기록 화면에서 MCP 호출을 함께 보여 줘야 할 때 | 5.6 |
| 정형 지표 SQL | agent에 SQL 템플릿으로 관리, 대시보드 API 대비 회귀 테스트 | 지표 정의 수정 시 세 곳을 함께 고치는 일이 반복될 때 백엔드 공통 집계 계층 검토 | 5.3 |
