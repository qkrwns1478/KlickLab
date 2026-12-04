-- MCP 서버(agent/app/mcp) 장기 토큰과 tool 호출 기록
--  * mcp_tokens     : 대시보드에서 발급한 개인 액세스 토큰. 원문은 저장하지 않고 SHA-256 해시만 둔다
--  * mcp_tool_calls : MCP tool 호출 기록 (agent 가 기록)
--  * klicklab_agent_ro(LLM·MCP 가 만든 SQL 을 실행하는 읽기 전용 롤)에는 두 테이블 모두 권한을 주지 않는다.
--    사용자 SQL 로 토큰 해시를 읽을 수 없어야 한다.

CREATE TABLE mcp_tokens (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      UUID         NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    sdk_key      VARCHAR(64)  NOT NULL,
    name         VARCHAR(100) NOT NULL,
    token_hash   CHAR(64)     NOT NULL UNIQUE,   -- SHA-256 hex
    token_prefix VARCHAR(16)  NOT NULL,          -- 목록에서 토큰을 구분하는 용도 (klk_ 다음 8자)
    scope        VARCHAR(50)  NOT NULL DEFAULT 'mcp:read',
    expires_at   TIMESTAMPTZ  NOT NULL,
    last_used_at TIMESTAMPTZ,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    revoked_at   TIMESTAMPTZ
);
CREATE INDEX idx_mcp_tokens_user ON mcp_tokens (user_id, created_at DESC);

CREATE TABLE mcp_tool_calls (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id     UUID        NOT NULL,
    sdk_key     VARCHAR(64) NOT NULL,
    token_id    BIGINT,                -- 장기 토큰으로 호출한 경우 mcp_tokens.id
    tool        VARCHAR(50) NOT NULL,
    input       JSONB       NOT NULL,
    status      VARCHAR(20) NOT NULL,  -- succeeded / tool_error / failed / rejected
    error       TEXT,
    row_count   INTEGER,
    duration_ms INTEGER,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_mcp_tool_calls_user_created ON mcp_tool_calls (user_id, created_at);

-- agent 는 토큰을 조회하고 마지막 사용 시각만 바꾼다. 조회 때 사용자 이메일·현재 sdk_key 를 users 에서 읽는다.
GRANT SELECT ON mcp_tokens TO klicklab_agent;
GRANT UPDATE (last_used_at) ON mcp_tokens TO klicklab_agent;
GRANT SELECT (id, email, sdk_key) ON users TO klicklab_agent;
GRANT INSERT ON mcp_tool_calls TO klicklab_agent;
