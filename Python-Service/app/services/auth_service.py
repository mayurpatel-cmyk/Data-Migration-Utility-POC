import logging
import secrets

from app.utils.config import make_client
from app.utils.web_security import ANGULAR_FRONTEND_URL
from app.utils.db_retry import call_with_retry, is_transient_network_error
from fastapi import HTTPException

logger = logging.getLogger(__name__)


def _field(value, name, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _data(value):
    return _field(value, "data", value)


def _network_unavailable() -> HTTPException:
    """A network failure is not a bad password / dead session: 503 tells the UI to retry instead of logging out."""
    return HTTPException(status_code=503, detail="Authentication service is temporarily unreachable. Please retry.")


class AuthService:
    @staticmethod
    def sign_up(email: str, password: str, full_name: str):
        try:
            response = make_client().auth.sign_up({
                "email": email,
                "password": password,
                "options": {
                    "data": {
                        "full_name": full_name
                    }
                }
            })
            return response.user
        except Exception as e:
            logger.warning("Sign-up failed (%s).", type(e).__name__)
            raise HTTPException(status_code=400, detail="Unable to create the account.")

    @staticmethod
    def login(email: str, password: str):
        try:
            client = make_client()
            response = call_with_retry(
                lambda: client.auth.sign_in_with_password({"email": email, "password": password}),
                max_retries=3, base_delay=0.3, label="auth.sign_in",
            )
            return response.session
        except Exception as e:
            if is_transient_network_error(e):
                raise _network_unavailable()
            raise HTTPException(status_code=401, detail="Invalid email or password")

    @staticmethod
    def _mfa_client(access_token: str, refresh_token: str):
        client = make_client()
        client.auth.set_session(access_token, refresh_token)
        return client

    @staticmethod
    def mfa_factors(access_token: str, refresh_token: str):
        try:
            response = _data(
                AuthService._mfa_client(access_token, refresh_token).auth.mfa.list_factors()
            )
            factors = _field(response, "all")
            if factors is None:
                raise RuntimeError("Supabase MFA factor response did not contain the factor list.")
            return factors
        except Exception as e:
            if is_transient_network_error(e):
                raise _network_unavailable()
            logger.warning("MFA factor lookup failed (%s: %s).", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=503, detail="Could not verify MFA status. Please retry.")

    @staticmethod
    def verified_totp_factors(access_token: str, refresh_token: str):
        return [
            factor
            for factor in AuthService.mfa_factors(access_token, refresh_token)
            if _field(factor, "factor_type") == "totp" and _field(factor, "status") == "verified"
        ]

    @staticmethod
    def challenge_and_verify_totp(
        access_token: str,
        refresh_token: str,
        factor_id: str,
        code: str,
    ):
        try:
            client = AuthService._mfa_client(access_token, refresh_token)
            result = _data(
                client.auth.mfa.challenge_and_verify({"factor_id": factor_id, "code": code})
            )
            session = _field(result, "session") or client.auth.get_session()
            if not session:
                raise RuntimeError("Supabase did not return an upgraded session after MFA verification.")
            return session
        except Exception as e:
            if is_transient_network_error(e):
                raise _network_unavailable()
            logger.warning("MFA verification failed (%s: %s).", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=401, detail="The authenticator code is invalid or expired.")

    @staticmethod
    def start_totp_enrollment(access_token: str, refresh_token: str):
        try:
            client = AuthService._mfa_client(access_token, refresh_token)

            # An abandoned enrollment leaves an unverified factor behind; remove it so enrolling again cannot conflict.
            listed = _data(client.auth.mfa.list_factors())
            for factor in _field(listed, "all") or []:
                if _field(factor, "factor_type") == "totp" and _field(factor, "status") != "verified":
                    client.auth.mfa.unenroll({"factor_id": _field(factor, "id")})

            enrollment = _data(client.auth.mfa.enroll({
                "factor_type": "totp",
                "friendly_name": f"SureShift authenticator {secrets.token_hex(3)}",
                "issuer": "SureShift",
            }))
            totp = _field(enrollment, "totp")
            enrollment_data = {
                "id": _field(enrollment, "id"),
                "qr_code": _field(totp, "qr_code"),
                "secret": _field(totp, "secret"),
            }
            if not all(enrollment_data.values()):
                raise RuntimeError("Supabase returned incomplete TOTP enrollment data.")
            return enrollment_data
        except Exception as e:
            if is_transient_network_error(e):
                raise _network_unavailable()
            logger.warning("TOTP enrollment could not be started (%s: %s).", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=400, detail="Could not start authenticator setup.")

    @staticmethod
    def unenroll_totp(access_token: str, refresh_token: str, factor_id: str):
        try:
            client = AuthService._mfa_client(access_token, refresh_token)
            client.auth.mfa.unenroll({"factor_id": factor_id})
        except Exception as e:
            if is_transient_network_error(e):
                raise _network_unavailable()
            logger.warning("TOTP factor removal failed (%s: %s).", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=400, detail="Could not remove the authenticator.")

    @staticmethod
    def refresh_token(refresh_token: str):
        client = make_client()
        try:
            response = call_with_retry(
                lambda: client.auth.refresh_session(refresh_token),
                max_retries=3, base_delay=0.3, label="auth.refresh_session",
            )
            return response.session
        except Exception as e:
            if is_transient_network_error(e):
                raise _network_unavailable()
            raise HTTPException(status_code=401, detail="Session expired. Please log in again.")

    @staticmethod
    def sign_out(access_token: str, refresh_token: str):
        client = make_client()
        client.auth.set_session(access_token, refresh_token)
        client.auth.sign_out()

    @staticmethod
    def reset_password(email: str):
        try:
            make_client().auth.reset_password_email(
                email, 
                options={"redirect_to": f"{ANGULAR_FRONTEND_URL}/login"}
            )
            return True
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @staticmethod
    def update_email(new_email: str, access_token: str, refresh_token: str):
        try:
            client = make_client()
            client.auth.set_session(access_token, refresh_token)
            response = client.auth.update_user({"email": new_email})
            return response.user, client.auth.get_session()
        except Exception as e:
            logger.warning("Email update failed (%s).", type(e).__name__)
            raise HTTPException(status_code=400, detail="Unable to update the email address.")