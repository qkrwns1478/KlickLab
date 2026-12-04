"""MCP 엔드포인트 인증: Bearer 토큰(JWT, 장기 토큰 klk_)과 Origin 을 검사하는 순수 ASGI 미들웨어.

검증한 사용자는 contextvar 에 넣고, tool 은 current_mcp_user() 로만 꺼낸다.
tool 인자로 sdk_key 를 받지 않으므로 다른 테넌트의 데이터에 접근할 방법이 없다.
"""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth import AuthUser, InvalidToken, verify_access_token
from app.config import Settings
from app.mcp.tokens import TokenVerifier, is_long_lived


@dataclass(frozen=True)
class McpUser(AuthUser):
    """MCP 요청의 사용자. 장기 토큰으로 들어왔으면 token_id 가 있다 (JWT 는 None)."""

    token_id: int | None = None


_user: ContextVar[McpUser | None] = ContextVar("mcp_user", default=None)


def current_mcp_user() -> McpUser:
    user = _user.get()
    if user is None:
        raise RuntimeError("MCP 요청에 인증 정보가 없다.")
    return user


def _bearer_token(headers: list[tuple[bytes, bytes]]) -> str:
    for key, value in headers:
        if key == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            return token.strip() if scheme.lower() == "bearer" else ""
    return ""


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> str | None:
    for key, value in headers:
        if key == name:
            return value.decode("latin-1")
    return None


class McpAuthMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        settings_provider: Callable[[], Settings],
        verifier_provider: Callable[[Settings], TokenVerifier],
    ):
        self._app = app
        self._settings = settings_provider
        self._verifier = verifier_provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        settings = self._settings()
        headers = scope["headers"]

        # DNS rebinding 방지: Origin 이 있으면 허용 목록에 있어야 한다 (CLI 는 보내지 않는다)
        origin = _header(headers, b"origin")
        allowed = settings.cors_origins
        if origin is not None and origin not in allowed and "*" not in allowed:
            response = JSONResponse({"error": "허용되지 않은 Origin 입니다."}, status_code=403)
            await response(scope, receive, send)
            return

        try:
            user = await self._authenticate(_bearer_token(headers), settings)
        except InvalidToken as e:
            response = JSONResponse(
                {"error": str(e)}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
            await response(scope, receive, send)
            return

        token = _user.set(user)
        try:
            await self._app(scope, receive, send)
        finally:
            _user.reset(token)

    async def _authenticate(self, token: str, settings: Settings) -> McpUser:
        if is_long_lived(token):  # klk_ 로 시작하면 장기 토큰, 아니면 기존 access token(JWT)
            verified = await self._verifier(settings).verify(token)
            return McpUser(verified.user_id, verified.email, verified.sdk_key, verified.token_id)
        user = verify_access_token(token, settings)
        return McpUser(user.user_id, user.email, user.sdk_key)
