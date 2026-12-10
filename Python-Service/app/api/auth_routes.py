import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from app.services.auth_service import AuthService
from app.api.dependencies.auth import get_current_user, invalidate_token
from app.services.auth_rate_limiter import enforce_auth_rate_limit
from app.utils.web_security import (
    ACCESS_COOKIE_NAME,
    CSRF_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    clear_session_cookies,
    create_csrf_token,
    set_csrf_cookie,
    set_session_cookies,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class UpdateEmailPayload(BaseModel):
    new_email: str
class LoginPayload(BaseModel):
    email: str
    password: str

class SignUpPayload(BaseModel):
    email: str
    password: str
    full_name: str 

class ForgotPasswordPayload(BaseModel):
    email: str

@router.post("/signup")
def signup(payload: SignUpPayload, request: Request):
    enforce_auth_rate_limit(request, "signup", payload.email)
    user = AuthService.sign_up(payload.email, payload.password, payload.full_name)
    return {"success": True, "message": "User created successfully", "user_id": user.id}

@router.post("/login")
def login(payload: LoginPayload, request: Request, response: Response):
    enforce_auth_rate_limit(request, "login", payload.email)
    session = AuthService.login(payload.email, payload.password)
    csrf_token = set_session_cookies(response, session)
    return {
        "success": True,
        "csrf_token": csrf_token,
        "user": {
            "id": session.user.id,
            "email": session.user.email,
            "full_name": session.user.user_metadata.get("full_name", "")
        }
    }

@router.post("/refresh")
def refresh_session(request: Request, response: Response):
    enforce_auth_rate_limit(request, "refresh")
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if not refresh_token:
        error_response = JSONResponse(
            status_code=401,
            content={"detail": "Session expired. Please log in again."},
        )
        clear_session_cookies(error_response)
        return error_response
    try:
        session = AuthService.refresh_token(refresh_token)
    except HTTPException as exc:
        if exc.status_code == 401:
            error_response = JSONResponse(status_code=401, content={"detail": exc.detail})
            clear_session_cookies(error_response)
            return error_response
        raise
    csrf_token = set_session_cookies(
        response,
        session,
        request.cookies.get(CSRF_COOKIE_NAME) or create_csrf_token(),
    )
    return {
        "success": True,
        "csrf_token": csrf_token,
    }

@router.post("/logout")
def logout_user(request: Request):
    access_token = request.cookies.get(ACCESS_COOKIE_NAME)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    invalidate_token(access_token)
    response = JSONResponse(content={"success": True, "message": "Successfully logged out."})
    clear_session_cookies(response)
    if access_token and refresh_token:
        try:
            AuthService.sign_out(access_token, refresh_token)
        except Exception as exc:
            logger.warning("Supabase sign-out failed (%s); browser cookies were cleared.", type(exc).__name__)
            response = JSONResponse(
                status_code=503,
                content={"detail": "Local session cleared, but the authentication service could not revoke it."},
            )
            clear_session_cookies(response)
    return response

@router.post("/forgot-password")
def forgot_password(payload: ForgotPasswordPayload, request: Request):
    enforce_auth_rate_limit(request, "forgot-password", payload.email)
    AuthService.reset_password(payload.email)
    return {
        "success": True, 
        "message": "If that email exists, a reset link has been sent."
    }

@router.get("/csrf")
def csrf(request: Request, response: Response):
    csrf_token = request.cookies.get(CSRF_COOKIE_NAME) or create_csrf_token()
    set_csrf_cookie(response, csrf_token)
    return {"csrf_token": csrf_token}

@router.get("/session")
def get_session(request: Request, current_user = Depends(get_current_user)):
    return {
        "success": True,
        "csrf_token": request.cookies.get(CSRF_COOKIE_NAME),
        "user": {
            "id": current_user.id,
            "email": current_user.email,
            "full_name": (getattr(current_user, "user_metadata", None) or {}).get("full_name", ""),
        },
    }

@router.put("/update-email")
def update_email(
    payload: UpdateEmailPayload,
    request: Request,
    response: Response,
    current_user = Depends(get_current_user),
):
    access_token = request.cookies.get(ACCESS_COOKIE_NAME)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if not access_token or not refresh_token:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    _, session = AuthService.update_email(payload.new_email, access_token, refresh_token)
    if session:
        set_session_cookies(response, session, request.cookies.get(CSRF_COOKIE_NAME))
    return {
        "success": True, 
        "message": "Check your new email address for a confirmation link."
    }