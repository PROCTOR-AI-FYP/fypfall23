from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
from fastapi import Response

from app.config import settings
from app.models import Role
from app.security import create_access_token, decode_access_token, renew_session_cookie


def token(minutes_left):
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": "11111111-1111-1111-1111-111111111111", "role": Role.TEACHER.value,
                       "iat": now - timedelta(minutes=5), "exp": now + timedelta(minutes=minutes_left)},
                      settings.jwt_secret, algorithm=settings.jwt_algorithm)


def request(path, cookie):
    return SimpleNamespace(url=SimpleNamespace(path=path), cookies={settings.session_cookie_name: cookie} if cookie else {})


def cookie_of(response):
    header = next(v.decode() for k, v in response.raw_headers if k == b"set-cookie")
    return header.split("=", 1)[1].split(";", 1)[0]


def test_renews_when_less_than_half_remains():
    response = Response()
    assert renew_session_cookie(request("/api/notifications", token(10)), response)
    renewed = decode_access_token(cookie_of(response))
    assert renewed["sub"] == "11111111-1111-1111-1111-111111111111" and renewed["role"] == "teacher"
    assert renewed["exp"] - datetime.now(timezone.utc).timestamp() > settings.jwt_expire_minutes * 60 - 5


def test_no_renewal_when_fresh_expired_failed_or_auth_route():
    assert not renew_session_cookie(request("/api/notifications", token(settings.jwt_expire_minutes - 1)), Response())
    assert not renew_session_cookie(request("/api/notifications", token(-1)), Response())
    assert not renew_session_cookie(request("/api/notifications", None), Response())
    assert not renew_session_cookie(request("/api/auth/logout", token(5)), Response())
    assert not renew_session_cookie(request("/socket.io/", token(5)), Response())
    assert not renew_session_cookie(request("/api/notifications", token(5)), Response(status_code=401))


def test_does_not_override_a_cookie_the_route_already_set():
    response = Response()
    response.set_cookie(settings.session_cookie_name, "fresh-login")
    assert not renew_session_cookie(request("/api/auth/me", token(5)), response)
    assert cookie_of(response) == "fresh-login"
