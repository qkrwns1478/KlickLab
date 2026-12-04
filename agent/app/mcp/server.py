"""MCP 서버 조립. stateless HTTP + JSON 응답으로 /mcp 에 마운트한다."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from fastapi import FastAPI
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings, get_settings
from app.mcp.auth import McpAuthMiddleware
from app.mcp.instrument import instrument_tools
from app.mcp.prompts import register_prompts
from app.mcp.resources import register_resources
from app.mcp.runtime import get_runtime
from app.mcp.tools.explore import register_explore_tools
from app.mcp.tools.metrics import register_metrics_tools

MOUNT_PATH = "/mcp"
# initialize 응답의 serverInfo.version. pyproject.toml 의 version 과 함께 올린다
SERVER_VERSION = "2.0.0"

_INSTRUCTIONS = (
    "KlickLab 웹 분석 데이터를 읽기 전용으로 탐색한다. 자주 묻는 지표(개요, 페이지, 유입, 퍼널, "
    "이탈, 기간 비교, KPI 리포트)는 get_* / compare_periods 정형 tool 을 먼저 쓰고, 맞는 tool 이 "
    "없을 때만 search_knowledge 로 계산식, describe_table 로 컬럼을 확인한 뒤 run_sql 로 조회한다. "
    "klicklab://catalog/* resource 로 테이블·지표·용어·예시 카탈로그를 읽고, "
    "prompt(weekly_report, engagement_drop_analysis, funnel_bottleneck, ask_data)로 "
    "분석 절차를 받을 수 있다."
)


def settings_for(app: FastAPI) -> Settings:
    """REST 의존성과 같은 설정을 쓴다 (dependency_overrides 가 있으면 그것을 따른다)."""
    return app.dependency_overrides.get(get_settings, get_settings)()


def build_mcp(app: FastAPI) -> MCPServer[Any]:
    mcp = MCPServer("klicklab", version=SERVER_VERSION, instructions=_INSTRUCTIONS)
    instrument_tools(mcp, app, lambda: settings_for(app))  # 이후 등록하는 tool 을 모두 감싼다
    register_explore_tools(mcp, app, lambda: settings_for(app))
    register_metrics_tools(mcp, app, lambda: settings_for(app))
    register_resources(mcp)
    register_prompts(mcp)
    return mcp


def build_mcp_app(app: FastAPI) -> tuple[MCPServer[Any], ASGIApp]:
    """인증 미들웨어로 감싼 MCP ASGI 앱. 세션 매니저는 lifespan 에서 따로 실행해야 한다."""
    mcp = build_mcp(app)
    inner = mcp.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        # Host 검사는 localhost 만 허용하므로 끄고, Origin 은 McpAuthMiddleware 가 본다
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    auth = McpAuthMiddleware(
        inner, lambda: settings_for(app), lambda settings: get_runtime(app, settings).verifier
    )
    return mcp, auth


class _LazyMcp:
    """lifespan 이 만든 MCP 앱으로 요청을 넘긴다 (세션 매니저는 run 을 한 번만 할 수 있다)."""

    def __init__(self, app: FastAPI):
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        target: ASGIApp | None = getattr(self._app.state, "mcp_app", None)
        if target is None:  # lifespan 이 시작되기 전
            response = JSONResponse({"error": "MCP 서버가 준비되지 않았다."}, status_code=503)
            await response(scope, receive, send)
            return
        await target(scope, receive, send)


def mount_mcp(app: FastAPI) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """/mcp 와 /mcp/ 를 모두 MCP 앱으로 연결하고, lifespan 에 넣을 컨텍스트 팩토리를 돌려준다."""
    lazy = _LazyMcp(app)

    class Exact:
        """Mount 의 슬래시 리다이렉트(307)에 기대지 않고 /mcp 를 /mcp/ 와 같게 처리한다."""

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            child = dict(scope)
            child["path"] = MOUNT_PATH + "/"
            child["raw_path"] = (MOUNT_PATH + "/").encode()
            child["root_path"] = scope.get("root_path", "") + MOUNT_PATH
            await lazy(child, receive, send)

    app.router.routes.append(Route(MOUNT_PATH, Exact(), include_in_schema=False))
    app.router.routes.append(Mount(MOUNT_PATH, lazy))

    @asynccontextmanager
    async def run(target: FastAPI) -> AsyncIterator[None]:
        mcp, mcp_app = build_mcp_app(target)
        target.state.mcp_runtime = None  # 첫 요청에서 지연 생성한다
        async with mcp.session_manager.run():
            target.state.mcp_app = mcp_app
            try:
                yield
            finally:
                target.state.mcp_app = None
        runtime, target.state.mcp_runtime = target.state.mcp_runtime, None
        if runtime is not None:
            await runtime.aclose()  # 진행 중인 호출 기록을 마저 저장하고 연결을 닫는다

    return run
