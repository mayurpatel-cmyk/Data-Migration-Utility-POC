import hashlib
import ipaddress
import os
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Iterable

from fastapi import HTTPException, Request

_ATTEMPTS: Dict[str, Deque[float]] = defaultdict(deque)
_LOCK = threading.Lock()
_TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").strip().lower() in ("true", "1", "yes")
_MAX_BUCKETS = 10_000

_LIMITS = {
    "login": (5, 15 * 60),
    "refresh": (30, 60),
    "mfa-verify": (5, 15 * 60),
    "mfa-enroll": (5, 15 * 60),
    "signup": (5, 60 * 60),
    "forgot-password": (5, 60 * 60),
}


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if _TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer


def _keys(request: Request, action: str, identifier: str) -> Iterable[str]:
    ip = _client_ip(request)
    yield f"{action}:ip:{ip}"
    if identifier:
        digest = hashlib.sha256(identifier.strip().lower().encode()).hexdigest()
        yield f"{action}:identity:{digest}"


def enforce_auth_rate_limit(request: Request, action: str, identifier: str = "") -> None:
    limit, window = _LIMITS[action]
    now = time.monotonic()
    keys = tuple(_keys(request, action, identifier))

    with _LOCK:
        cutoff = now - window
        for key in list(_ATTEMPTS):
            attempts = _ATTEMPTS[key]
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()
            if not attempts:
                _ATTEMPTS.pop(key, None)

        blocked_until = 0.0
        for key in keys:
            attempts = _ATTEMPTS.get(key, ())
            if len(attempts) >= limit:
                blocked_until = max(blocked_until, attempts[0] + window)
        if blocked_until:
            raise HTTPException(
                status_code=429,
                detail="Too many authentication attempts. Please try again later.",
                headers={"Retry-After": str(max(1, int(blocked_until - now)))},
            )
        if len(_ATTEMPTS) + sum(key not in _ATTEMPTS for key in keys) > _MAX_BUCKETS:
            raise HTTPException(
                status_code=429,
                detail="Authentication is temporarily busy. Please try again later.",
                headers={"Retry-After": "60"},
            )
        for key in keys:
            _ATTEMPTS[key].append(now)


def reset_auth_rate_limits() -> None:
    with _LOCK:
        _ATTEMPTS.clear()
