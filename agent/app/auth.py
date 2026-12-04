from dataclasses import dataclass

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings, get_settings

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthUser:
    user_id: str
    email: str
    sdk_key: str


class InvalidToken(Exception):
    """토큰이 없거나 검증에 실패했다. 메시지는 그대로 클라이언트에 보여도 된다."""


def verify_access_token(token: str, settings: Settings) -> AuthUser:
    """access token(HS256)을 검증해 AuthUser 를 만든다. 실패하면 InvalidToken."""
    if not token or not settings.jwt_secret:
        raise InvalidToken("인증이 필요합니다.")
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise InvalidToken("유효하지 않은 토큰입니다.") from None
    sdk_key = claims.get("sdk_key")
    if not sdk_key:
        raise InvalidToken("유효하지 않은 토큰입니다.")
    return AuthUser(str(claims.get("userId", "")), str(claims.get("email", "")), sdk_key)


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> AuthUser:
    """Spring 백엔드가 발급한 access token(HS256)을 검증하고 sdk_key 클레임을 꺼낸다."""
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "인증이 필요합니다.")
    try:
        return verify_access_token(credentials.credentials, settings)
    except InvalidToken as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(e)) from None
