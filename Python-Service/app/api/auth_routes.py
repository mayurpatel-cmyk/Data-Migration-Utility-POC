import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from app.services.auth_service import AuthService
from app.api.dependencies.auth import (
    get_current_user,
    invalidate_token,
    invalidate_user_auth_cache,
    token_assurance_level,
)
from app.services.auth_rate_limiter import enforce_auth_rate_limit
from app.utils.web_security import (
    ACCESS_COOKIE_NAME,
    CSRF_COOKIE_NAME,
    MFA_PENDING_ACCESS_COOKIE_NAME,
    MFA_PENDING_REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    clear_mfa_pending_cookies,
    clear_primary_session_cookies,
    clear_session_cookies,
    create_csrf_token,
    set_csrf_cookie,
    set_mfa_pending_cookies,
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

class TotpVerifyPayload(BaseModel):
    factor_id: str
    code: str = Field(pattern=r"^\d{6}$")

def _factor_field(factor, name, default=None):
    if isinstance(factor, dict):
        value = factor.get(name, default)
    else:
        value = getattr(factor, name, default)
    return default if value is None else value

@router.post("/signup")
def signup(payload: SignUpPayload, request: Request):
    enforce_auth_rate_limit(request, "signup", payload.email)
    user = AuthService.sign_up(payload.email, payload.password, payload.full_name)
    return {"success": True, "message": "User created successfully", "user_id": user.id}

@router.post("/login")
def login(payload: LoginPayload, request: Request, response: Response):
    enforce_auth_rate_limit(request, "login", payload.email)
    session = AuthService.login(payload.email, payload.password)
    factors = AuthService.verified_totp_factors(session.access_token, session.refresh_token)
    if factors:
        clear_primary_session_cookies(response)
        csrf_token = set_mfa_pending_cookies(
            response,
            session,
            request.cookies.get(CSRF_COOKIE_NAME) or create_csrf_token(),
        )
        return {
            "success": True,
            "mfa_required": True,
            "csrf_token": csrf_token,
            "factors": [
                {
                    "id": _factor_field(factor, "id"),
                    "friendly_name": _factor_field(factor, "friendly_name", "Authenticator"),
                }
                for factor in factors
            ],
        }

    clear_mfa_pending_cookies(response)
    csrf_token = set_session_cookies(
        response,
        session,
        request.cookies.get(CSRF_COOKIE_NAME) or create_csrf_token(),
    )
    return {
        "success": True,
        "csrf_token": csrf_token,
        "user": {
            "id": session.user.id,
            "email": session.user.email,
            "full_name": (session.user.user_metadata or {}).get("full_name", "")
        }
    }

@router.post("/mfa/verify")
def verify_login_mfa(payload: TotpVerifyPayload, request: Request, response: Response):
    enforce_auth_rate_limit(request, "mfa-verify", payload.factor_id)
    access_token = request.cookies.get(MFA_PENDING_ACCESS_COOKIE_NAME)
    refresh_token = request.cookies.get(MFA_PENDING_REFRESH_COOKIE_NAME)
    if not access_token or not refresh_token:
        raise HTTPException(status_code=401, detail="MFA login expired. Please log in again.")

    factors = AuthService.verified_totp_factors(access_token, refresh_token)
    if not any(_factor_field(factor, "id") == payload.factor_id for factor in factors):
        raise HTTPException(status_code=401, detail="The authenticator code is invalid or expired.")

    session = AuthService.challenge_and_verify_totp(
        access_token,
        refresh_token,
        payload.factor_id,
        payload.code,
    )
    if token_assurance_level(session.access_token) != "aal2":
        raise HTTPException(status_code=401, detail="MFA verification could not be completed.")
    csrf_token = set_session_cookies(
        response,
        session,
        request.cookies.get(CSRF_COOKIE_NAME) or create_csrf_token(),
    )
    clear_mfa_pending_cookies(response)
    return {
        "success": True,
        "csrf_token": csrf_token,
        "user": {
            "id": session.user.id,
            "email": session.user.email,
            "full_name": (session.user.user_metadata or {}).get("full_name", ""),
        },
    }

@router.get("/mfa/factors")
def list_mfa_factors(request: Request, current_user=Depends(get_current_user)):
    access_token = request.cookies.get(ACCESS_COOKIE_NAME)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    factors = AuthService.mfa_factors(access_token, refresh_token)
    return {
        "success": True,
        "factors": [
            {
                "id": _factor_field(factor, "id"),
                "factor_type": _factor_field(factor, "factor_type"),
                "status": _factor_field(factor, "status"),
                "friendly_name": _factor_field(factor, "friendly_name", "Authenticator"),
            }
            for factor in factors
        ],
    }

@router.post("/mfa/enroll")
def enroll_totp(request: Request, current_user=Depends(get_current_user)):
    enforce_auth_rate_limit(request, "mfa-enroll", str(current_user.id))
    access_token = request.cookies.get(ACCESS_COOKIE_NAME)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    enrollment = AuthService.start_totp_enrollment(access_token, refresh_token)
    return {
        "success": True,
        "factor_id": enrollment["id"],
        "qr_code": enrollment["qr_code"],
        "secret": enrollment["secret"],
    }

@router.post("/mfa/enroll/verify")
def verify_totp_enrollment(
    payload: TotpVerifyPayload,
    request: Request,
    response: Response,
    current_user=Depends(get_current_user),
):
    enforce_auth_rate_limit(request, "mfa-verify", payload.factor_id)
    access_token = request.cookies.get(ACCESS_COOKIE_NAME)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    factors = AuthService.mfa_factors(access_token, refresh_token)
    factor = next(
        (
            candidate for candidate in factors
            if _factor_field(candidate, "id") == payload.factor_id
            and _factor_field(candidate, "factor_type") == "totp"
            and _factor_field(candidate, "status") == "unverified"
        ),
        None,
    )
    if factor is None:
        raise HTTPException(status_code=400, detail="Authenticator enrollment is not pending.")

    session = AuthService.challenge_and_verify_totp(
        access_token,
        refresh_token,
        payload.factor_id,
        payload.code,
    )
    if token_assurance_level(session.access_token) != "aal2":
        raise HTTPException(status_code=401, detail="Authenticator verification could not be completed.")
    csrf_token = set_session_cookies(
        response,
        session,
        request.cookies.get(CSRF_COOKIE_NAME) or create_csrf_token(),
    )
    invalidate_user_auth_cache(str(current_user.id))
    return {
        "success": True,
        "csrf_token": csrf_token,
        "message": "Authenticator enabled.",
    }

@router.delete("/mfa/factors/{factor_id}")
def remove_totp_factor(
    factor_id: str,
    request: Request,
    current_user=Depends(get_current_user),
):
    access_token = request.cookies.get(ACCESS_COOKIE_NAME)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    factors = AuthService.verified_totp_factors(access_token, refresh_token)
    if not any(_factor_field(factor, "id") == factor_id for factor in factors):
        raise HTTPException(status_code=404, detail="Authenticator factor not found.")
    AuthService.unenroll_totp(access_token, refresh_token, factor_id)
    invalidate_user_auth_cache(str(current_user.id))
    return {"success": True, "message": "Authenticator removed."}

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
    factors = AuthService.verified_totp_factors(session.access_token, session.refresh_token)
    try:
        needs_mfa = bool(factors) and token_assurance_level(session.access_token) != "aal2"
    except HTTPException:
        needs_mfa = bool(factors)
    if needs_mfa:
        error_response = JSONResponse(
            status_code=401,
            content={"detail": "MFA verification is required. Please log in again."},
        )
        clear_session_cookies(error_response)
        return error_response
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
    clear_mfa_pending_cookies(response)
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
            clear_mfa_pending_cookies(response)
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