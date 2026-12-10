import asyncio
import logging
import sys
import ssl
import os
from contextlib import asynccontextmanager

# =========================================================
# SSL VERIFICATION (opt-in bypass only, never default)
# =========================================================
if os.getenv("DISABLE_SSL_VERIFY", "false").lower() in ("true", "1", "yes"):
    if os.getenv("ENVIRONMENT", "development").lower() not in ("local", "development", "dev"):
        raise RuntimeError(
            "DISABLE_SSL_VERIFY is set but ENVIRONMENT is not local/development. "
            "Refusing to disable TLS verification outside local dev."
        )
    try:
        ssl._create_default_https_context = ssl._create_unverified_context
    except AttributeError:
        pass

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.api.validation_routes import router as validation_router
from app.api.migration_routes import router as migration_router
from app.api.auth_routes import router as auth_router
from app.api.crm_routes import router as crm_router
from app.api.metadata_routes import router as metadata_router
from app.api.migration_history import router as migration_history
from app.api.file_migration_routes import router as file_migration_router
from app.api.run_routes import router as run_router
from app.services.staging_cleanup_service import run_staging_cleanup_loop
from app.services.network_probe_service import run_network_probe_loop
from app.utils.web_security import (
    ACCESS_COOKIE_NAME,
    ALLOWED_ORIGINS,
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    COOKIE_SECURE,
    MFA_PENDING_ACCESS_COOKIE_NAME,
    MFA_PENDING_REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    csrf_tokens_match,
    is_allowed_origin,
)


# =========================================================
# LIFESPAN (background jobs)
#   - staging-DB cleanup (hourly sweep)
#   - Supabase network probe (daily at NETWORK_PROBE_TIME, default 11:00)
# =========================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    background_tasks = [
        asyncio.create_task(run_staging_cleanup_loop(), name="staging-cleanup"),
        asyncio.create_task(run_network_probe_loop(), name="network-probe"),
    ]
    yield
    for task in background_tasks:
        task.cancel()
    await asyncio.gather(*background_tasks, return_exceptions=True)


logger = logging.getLogger(__name__)

app = FastAPI(title="Migration Engine", lifespan=lifespan)

# =========================================================
# CORS
# =========================================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(ALLOWED_ORIGINS),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", CSRF_HEADER_NAME],
)


@app.middleware("http")
async def enforce_browser_security(request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if not is_allowed_origin(origin):
            logger.warning("403 %s %s: untrusted origin %r (allowed=%s)", request.method, request.url.path, origin, list(ALLOWED_ORIGINS))
            return JSONResponse(status_code=403, content={"detail": "Untrusted request origin."})

        if any(request.cookies.get(name) for name in (
            ACCESS_COOKIE_NAME,
            REFRESH_COOKIE_NAME,
            MFA_PENDING_ACCESS_COOKIE_NAME,
            MFA_PENDING_REFRESH_COOKIE_NAME,
        )):
            cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
            header_token = request.headers.get(CSRF_HEADER_NAME, "")
            if not csrf_tokens_match(cookie_token, header_token):
                logger.warning(
                    "403 %s %s: CSRF mismatch (cookie present=%s, header present=%s, equal=%s)",
                    request.method, request.url.path, bool(cookie_token), bool(header_token), cookie_token == header_token,
                )
                return JSONResponse(status_code=403, content={"detail": "CSRF validation failed."})

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.path.startswith("/api/auth/"):
        response.headers["Cache-Control"] = "no-store"
    if COOKIE_SECURE:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

app.include_router(metadata_router)
app.include_router(migration_router)
app.include_router(migration_history)
app.include_router(file_migration_router)
app.include_router(auth_router, prefix="/api/auth", tags=["Auth"])
app.include_router(crm_router, prefix="/api/crm", tags=["CRM Connections"])
app.include_router(validation_router)
app.include_router(run_router)


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
    "main:app",
    host="0.0.0.0",
    port=int(os.getenv("PORT", 8000)),
    reload=os.getenv("ENVIRONMENT", "development").lower() in ("local", "development", "dev"),
    # Use 512MB for raw binary/text, or 750MB if the CSV is wrapped in JSON/Base64
    ws_max_size=750 * 1024 * 1024,  
    ws_ping_interval=30,
    ws_ping_timeout=120,  # Prevents timeout while server parses the 500MB payload
)