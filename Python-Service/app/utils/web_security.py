import hmac
import os
import re
import secrets
from typing import Optional

from fastapi import Response

ACCESS_COOKIE_NAME = "sureshift_access"
REFRESH_COOKIE_NAME = "sureshift_refresh"
MFA_PENDING_ACCESS_COOKIE_NAME = "sureshift_mfa_access"
MFA_PENDING_REFRESH_COOKIE_NAME = "sureshift_mfa_refresh"
CSRF_COOKIE_NAME = "sureshift_csrf"
CSRF_HEADER_NAME = "x-csrf-token"
MFA_PENDING_COOKIE_MAX_AGE = 10 * 60

_environment = os.getenv("ENVIRONMENT", "development").strip().lower()
_is_production = _environment in ("production", "prod", "staging")
_configured_origins = os.getenv("ALLOWED_ORIGINS")
if _is_production and not _configured_origins:
    raise RuntimeError("ALLOWED_ORIGINS must be configured outside local development.")

ALLOWED_ORIGINS = tuple(
    origin.strip().rstrip("/")
    for origin in (_configured_origins or "http://localhost:4200,http://127.0.0.1:4200").split(",")
    if origin.strip()
)
if _is_production and not ALLOWED_ORIGINS:
    raise RuntimeError("ALLOWED_ORIGINS must contain at least one frontend origin.")

if _is_production and any(
    not origin.startswith("https://") or "localhost" in origin or "127.0.0.1" in origin
    for origin in ALLOWED_ORIGINS
):
    raise RuntimeError("Production ALLOWED_ORIGINS must contain only public HTTPS origins.")

ANGULAR_FRONTEND_URL = os.getenv(
    "ANGULAR_FRONTEND_URL",
    "http://localhost:4200" if not _is_production else "",
).strip().rstrip("/")
FASTAPI_BACKEND_URL = os.getenv(
    "FASTAPI_BACKEND_URL",
    "http://localhost:8000" if not _is_production else "",
).strip().rstrip("/")
if _is_production:
    if ANGULAR_FRONTEND_URL not in ALLOWED_ORIGINS:
        raise RuntimeError("Production ANGULAR_FRONTEND_URL must exactly match an ALLOWED_ORIGINS entry.")
    if not FASTAPI_BACKEND_URL.startswith("https://"):
        raise RuntimeError("Production FASTAPI_BACKEND_URL must use HTTPS.")

_secure_setting = os.getenv("COOKIE_SECURE")
COOKIE_SECURE = (
    _secure_setting.strip().lower() in ("true", "1", "yes")
    if _secure_setting is not None
    else _is_production
)
if _is_production and not COOKIE_SECURE:
    raise RuntimeError("COOKIE_SECURE cannot be disabled outside local development.")

COOKIE_SAMESITE = os.getenv("COOKIE_SAMESITE", "lax").strip().lower()
if COOKIE_SAMESITE not in ("lax", "strict", "none"):
    raise ValueError("COOKIE_SAMESITE must be 'lax', 'strict', or 'none'.")
if COOKIE_SAMESITE == "none" and not COOKIE_SECURE:
    raise RuntimeError("SameSite=None requires secure cookies.")

REFRESH_COOKIE_MAX_AGE = int(os.getenv("REFRESH_COOKIE_MAX_AGE", str(30 * 24 * 60 * 60)))
_BEARER_SECRET = re.compile(r"(?i)\b(?:bearer|zoho-oauthtoken)\s+[A-Za-z0-9._~+/-]+=*")
_ASSIGNED_SECRET = re.compile(
    r"""(?i)\b(authorization|access_token|refresh_token|client_secret|password|api[_-]?key)\b(["']?)"""
    r"""(\s*[:=]\s*)(["']?)([^"'\s,;&}]+)"""
)


def is_allowed_origin(origin: Optional[str]) -> bool:
    return bool(origin and origin.rstrip("/") in ALLOWED_ORIGINS)


def create_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_tokens_match(cookie_token: str, header_token: str) -> bool:
    return bool(cookie_token and header_token and hmac.compare_digest(cookie_token, header_token))


def redact_sensitive_text(value: str) -> str:
    value = _BEARER_SECRET.sub("[REDACTED]", value)
    return _ASSIGNED_SECRET.sub(
        lambda match: (
            f"{match.group(1)}{match.group(2)}{match.group(3)}"
            f"{match.group(4)}[REDACTED]{match.group(4)}"
        ),
        value,
    )


def set_csrf_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        max_age=REFRESH_COOKIE_MAX_AGE,
        path="/",
        secure=COOKIE_SECURE,
        httponly=False,
        samesite=COOKIE_SAMESITE,
    )


def set_session_cookies(response: Response, session, csrf_token: Optional[str] = None) -> str:
    access_max_age = max(1, int(getattr(session, "expires_in", 3600) or 3600))
    response.set_cookie(
        ACCESS_COOKIE_NAME,
        session.access_token,
        max_age=access_max_age,
        path="/",
        secure=COOKIE_SECURE,
        httponly=True,
        samesite=COOKIE_SAMESITE,
    )
    response.set_cookie(
        REFRESH_COOKIE_NAME,
        session.refresh_token,
        max_age=REFRESH_COOKIE_MAX_AGE,
        path="/",
        secure=COOKIE_SECURE,
        httponly=True,
        samesite=COOKIE_SAMESITE,
    )
    token = csrf_token or create_csrf_token()
    set_csrf_cookie(response, token)
    return token


def set_mfa_pending_cookies(response: Response, session, csrf_token: Optional[str] = None) -> str:
    for name, value in (
        (MFA_PENDING_ACCESS_COOKIE_NAME, session.access_token),
        (MFA_PENDING_REFRESH_COOKIE_NAME, session.refresh_token),
    ):
        response.set_cookie(
            name,
            value,
            max_age=MFA_PENDING_COOKIE_MAX_AGE,
            path="/api/auth/mfa",
            secure=COOKIE_SECURE,
            httponly=True,
            samesite=COOKIE_SAMESITE,
        )
    token = csrf_token or create_csrf_token()
    set_csrf_cookie(response, token)
    return token


def clear_primary_session_cookies(response: Response) -> None:
    for name in (ACCESS_COOKIE_NAME, REFRESH_COOKIE_NAME):
        response.delete_cookie(
            name,
            path="/",
            secure=COOKIE_SECURE,
            httponly=True,
            samesite=COOKIE_SAMESITE,
        )


def clear_mfa_pending_cookies(response: Response) -> None:
    for name in (MFA_PENDING_ACCESS_COOKIE_NAME, MFA_PENDING_REFRESH_COOKIE_NAME):
        response.delete_cookie(
            name,
            path="/api/auth/mfa",
            secure=COOKIE_SECURE,
            httponly=True,
            samesite=COOKIE_SAMESITE,
        )


def clear_session_cookies(response: Response) -> None:
    for name, httponly in (
        (ACCESS_COOKIE_NAME, True),
        (REFRESH_COOKIE_NAME, True),
        (CSRF_COOKIE_NAME, False),
    ):
        response.delete_cookie(
            name,
            path="/",
            secure=COOKIE_SECURE,
            httponly=httponly,
            samesite=COOKIE_SAMESITE,
        )
