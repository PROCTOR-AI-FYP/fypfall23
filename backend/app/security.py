"""App session JWTs, the session cookie, and email-derived role logic.

This module is the single place that decides what role a self-provisioned
account gets from its email: only a six-digit local part (a registration
number) is ever auto-provisioned, and only as a student. Staff roles come
exclusively from an Admin (routers/admin_users.py).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from fastapi import Response

from app.config import settings
from app.models import STUDENT_LOCAL_PART_RE, Role

JWT_SUBJECT_CLAIM = "sub"
JWT_ROLE_CLAIM = "role"
JWT_EXPIRY_CLAIM = "exp"


def normalize_email(email: str) -> str:
    return email.strip().lower()


def local_part_of(email: str) -> str:
    return email.split("@", 1)[0]


def email_domain_of(email: str) -> str:
    parts = email.split("@", 1)
    return parts[1] if len(parts) == 2 else ""


def is_allowed_domain(email: str) -> bool:
    domain = email_domain_of(email).lower()
    return domain in settings.allowed_email_domains


def is_student_domain(email: str) -> bool:
    """True if the email is on the student-specific domain."""
    return email_domain_of(email).lower() == settings.student_email_domain.lower()


def is_student_shaped_local_part(local_part: str) -> bool:
    """True if the local part is exactly six digits -> a registration number."""
    return bool(STUDENT_LOCAL_PART_RE.match(local_part))


def create_access_token(*, user_id: str, role: Role) -> str:
    """Issue the app's own session JWT.

    The role claim is informational only: deps.get_current_user re-reads the
    role (and account status) from the users table on every request.
    """
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        JWT_SUBJECT_CLAIM: user_id,
        JWT_ROLE_CLAIM: role.value,
        "iat": now,
        JWT_EXPIRY_CLAIM: now + timedelta(minutes=settings.jwt_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    return jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=[settings.jwt_algorithm],
        options={"require": [JWT_SUBJECT_CLAIM, JWT_EXPIRY_CLAIM, "iat"]},
    )


def _cookie_attributes() -> dict[str, Any]:
    return {
        "httponly": True,
        "secure": settings.session_cookie_secure,
        "samesite": settings.session_cookie_samesite,
        "domain": settings.session_cookie_domain or None,
        "path": "/",
    }


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        settings.session_cookie_name, token, max_age=settings.jwt_expire_minutes * 60, **_cookie_attributes()
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(settings.session_cookie_name, **_cookie_attributes())


# Requests that must not have their cookie rewritten (they set or clear it themselves).
_NO_RENEW_PATHS = ("/api/auth/session", "/api/auth/logout")


def renew_session_cookie(request, response) -> bool:
    """Sliding session: re-issue a still-valid cookie once less than half its lifetime remains.

    Long exams keep the teacher signed in while the page is in use; an idle browser
    still expires after jwt_expire_minutes. Role and status are re-read from the
    database on every request, so renewal never extends a disabled account.
    """
    path = request.url.path
    if not path.startswith("/api/") or path in _NO_RENEW_PATHS or response.status_code >= 400:
        return False
    if any(key.lower() == b"set-cookie" for key, _ in response.raw_headers):
        return False
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        return False
    try:
        payload = decode_access_token(token)
        role = Role(payload.get(JWT_ROLE_CLAIM))
    except (jwt.PyJWTError, ValueError):
        return False
    remaining = payload[JWT_EXPIRY_CLAIM] - datetime.now(timezone.utc).timestamp()
    if remaining > settings.jwt_expire_minutes * 30:   # more than half left
        return False
    set_session_cookie(response, create_access_token(user_id=str(payload[JWT_SUBJECT_CLAIM]), role=role))
    return True
