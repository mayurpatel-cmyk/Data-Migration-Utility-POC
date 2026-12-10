import logging

from app.utils.config import make_client
from app.utils.web_security import ANGULAR_FRONTEND_URL
from app.utils.db_retry import call_with_retry, is_transient_network_error
from fastapi import HTTPException

logger = logging.getLogger(__name__)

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