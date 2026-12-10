import hashlib
import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException, Request

from app.utils.config import supabase
from app.utils.db_retry import call_with_retry, is_transient_network_error

logger = logging.getLogger(__name__)

# One Supabase /auth/v1/user round-trip PER request is wasteful, and under a burst of concurrent requests (page
# load, repeated filter clicks) a socket error such as WinError 10035 was reported as "Authentication failed" (401),
# which the UI treats as an expired session. Now: verified tokens are cached briefly, the check is retried on
# transient network errors, and a network problem is a retryable 503 -- only a genuinely bad token is a 401.
CACHE_TTL_SECONDS = float(os.getenv("AUTH_CACHE_TTL_SECONDS", "30"))
CACHE_MAX_ENTRIES = 1000

_cache: Dict[str, Tuple[float, Any]] = {}
_cache_lock = threading.Lock()


def _cache_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()  # raw tokens are never kept in the cache


def _cached_user(key: str) -> Optional[Any]:
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        _cache.pop(key, None)
    return None


def _remember(key: str, user: Any) -> None:
    with _cache_lock:
        if len(_cache) >= CACHE_MAX_ENTRIES:
            now = time.monotonic()
            for k in [k for k, (expires, _) in _cache.items() if expires <= now]:
                _cache.pop(k, None)
            if len(_cache) >= CACHE_MAX_ENTRIES:
                _cache.clear()
        _cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, user)


def get_user_from_token(token: str):
    key = _cache_key(token)
    cached = _cached_user(key)
    if cached is not None:
        return cached

    try:
        user_response = call_with_retry(
            lambda: supabase.auth.get_user(token), max_retries=4, base_delay=0.2, label="auth.get_user"
        )

        if not user_response or not user_response.user:
            raise HTTPException(status_code=401, detail="Invalid session.")

        _remember(key, user_response.user)
        return user_response.user

    except HTTPException:
        raise
    except Exception as e:
        if is_transient_network_error(e):
            logger.warning("Token verification could not reach Supabase after retries (%s).", type(e).__name__)
            raise HTTPException(status_code=503, detail="Authentication service is temporarily unreachable. Please retry.")
        logger.warning("Token verification failed (%s).", type(e).__name__)
        raise HTTPException(status_code=401, detail="Authentication failed.")


def invalidate_token(token: Optional[str]) -> None:
    if token:
        with _cache_lock:
            _cache.pop(_cache_key(token), None)


def get_current_user(request: Request):
    from app.utils.web_security import ACCESS_COOKIE_NAME

    token = request.cookies.get(ACCESS_COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    return get_user_from_token(token)