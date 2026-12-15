"""
Retry helpers for Supabase (PostgREST / Storage over httpx).

Some networks (corporate Wi-Fi, captive portals, VPNs, SSL-inspecting proxies, flaky ISPs) silently drop, reset or
stall long-lived pooled connections and large uploads. The request itself is fine -- the very next attempt on a
fresh connection succeeds. Those failures are transient, so they are retried with backoff. Anything else (bad
filter, auth, a real HTTP error response) propagates immediately.

Only wrap idempotent operations (selects, upserts, `x-upsert` uploads, updates by key).
"""
import logging
import ssl
import time
from typing import Any, Callable, Optional, TypeVar

import httpx

logger = logging.getLogger(__name__)

T = TypeVar("T")

TRANSIENT_WINERRORS = {10035, 10053, 10054, 10060}  # WOULDBLOCK, ABORTED, RESET, TIMED OUT


def is_transient_network_error(exc: Optional[BaseException]) -> bool:
    """True for a dropped / reset / timed-out connection, looking through __cause__ / __context__ chains."""
    seen: set = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        # TransportError covers connect/read/write/pool timeouts, resets and HTTP/2 protocol errors.
        if isinstance(exc, (httpx.TransportError, ssl.SSLEOFError, ConnectionError, TimeoutError)):
            return True
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in TRANSIENT_WINERRORS:
            return True
        if type(exc).__name__ == "AuthRetryableError":  # supabase-auth's wrapper for network failures
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def call_with_retry(fn: Callable[[], T], *, max_retries: int = 3, base_delay: float = 0.5, label: str = "supabase call") -> T:
    """Run `fn()`, retrying (linear backoff) only on transient connection failures."""
    last_exc: Optional[BaseException] = None
    for attempt in range(1, max_retries + 1):
        try:
            return fn()
        except Exception as exc:
            if not is_transient_network_error(exc):
                raise
            last_exc = exc
            logger.warning("[NET] %s: connection error on attempt %d/%d (%s: %s)",
                           label, attempt, max_retries, type(exc).__name__, exc)
            if attempt < max_retries:
                time.sleep(base_delay * attempt)
    assert last_exc is not None
    raise last_exc


def execute_with_retry(query: Any, max_retries: int = 3, base_delay: float = 0.3) -> Any:
    """Run a Supabase query builder's `.execute()` with transient-failure retries."""
    return call_with_retry(query.execute, max_retries=max_retries, base_delay=base_delay, label="supabase query")