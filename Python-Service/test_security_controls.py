import os
import base64
import json
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException, Request, Response

from app.api.auth_routes import LoginPayload, TotpVerifyPayload, login, verify_login_mfa
from app.api.dependencies.auth import get_current_user, get_user_from_token
from app.services import oauth_state_store
from app.services.auth_rate_limiter import enforce_auth_rate_limit, reset_auth_rate_limits
from app.services.validation_session_access import (
    set_validation_session_owner,
    validation_session_is_owned,
)
from app.utils.web_security import (
    ACCESS_COOKIE_NAME,
    CSRF_COOKIE_NAME,
    MFA_PENDING_ACCESS_COOKIE_NAME,
    MFA_PENDING_REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    csrf_tokens_match,
    is_allowed_origin,
    redact_sensitive_text,
)
from app.utils.csv_safety import (
    spreadsheet_safe_cell,
    spreadsheet_safe_header,
    spreadsheet_safe_row,
)


class OAuthStateStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = os.path.join(self.temp_dir.name, "oauth-states.db")
        self.database_patch = patch(
            "app.services.oauth_state_store._database_path",
            return_value=self.database_path,
        )
        self.database_patch.start()

    def tearDown(self):
        self.database_patch.stop()
        self.temp_dir.cleanup()

    def test_oauth_state_is_bound_to_provider_and_consumed_once(self):
        state = oauth_state_store.create_oauth_state(
            "salesforce",
            "user-1",
            "source",
            {"environment": "sandbox", "code_verifier": "verifier"},
        )

        self.assertIsNone(oauth_state_store.consume_oauth_state(state, "zoho"))
        self.assertIsNone(oauth_state_store.consume_oauth_state(state, "salesforce"))

        state = oauth_state_store.create_oauth_state(
            "salesforce",
            "user-1",
            "source",
            {"environment": "sandbox", "code_verifier": "verifier"},
        )
        self.assertEqual(
            oauth_state_store.consume_oauth_state(state, "salesforce"),
            {
                "provider": "salesforce",
                "user_id": "user-1",
                "side": "source",
                "environment": "sandbox",
                "code_verifier": "verifier",
            },
        )
        self.assertIsNone(oauth_state_store.consume_oauth_state(state, "salesforce"))

    def test_expired_oauth_state_is_rejected(self):
        with patch("app.services.oauth_state_store.time.time", return_value=1000):
            state = oauth_state_store.create_oauth_state("zoho", "user-1", "target")

        with patch(
            "app.services.oauth_state_store.time.time",
            return_value=1000 + oauth_state_store.STATE_TTL_SECONDS + 1,
        ):
            self.assertIsNone(oauth_state_store.consume_oauth_state(state, "zoho"))

    def test_state_rejects_invalid_provider_and_side(self):
        with self.assertRaises(ValueError):
            oauth_state_store.create_oauth_state("unknown", "user-1", "source")
        with self.assertRaises(ValueError):
            oauth_state_store.create_oauth_state("zoho", "user-1", "admin")
        self.assertIsNone(oauth_state_store.consume_oauth_state("not-a-state", "zoho"))

    def test_tampered_state_does_not_consume_the_original(self):
        state = oauth_state_store.create_oauth_state("hubspot", "user-1", "target")
        tampered = state[:-1] + ("A" if state[-1] != "A" else "B")

        self.assertIsNone(oauth_state_store.consume_oauth_state(tampered, "hubspot"))
        self.assertEqual(
            oauth_state_store.consume_oauth_state(state, "hubspot")["user_id"],
            "user-1",
        )


class ValidationSessionOwnershipTests(unittest.TestCase):
    def test_only_the_recorded_owner_can_access_a_session(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = os.path.join(temp_dir, "validation.db")
            connection = sqlite3.connect(db_path)
            connection.execute("CREATE TABLE session_meta (key TEXT PRIMARY KEY, value TEXT)")
            set_validation_session_owner(connection, "user-1")
            connection.commit()
            connection.close()

            self.assertTrue(validation_session_is_owned(db_path, "user-1"))
            self.assertFalse(validation_session_is_owned(db_path, "user-2"))

    def test_legacy_or_missing_sessions_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = os.path.join(temp_dir, "legacy.db")
            sqlite3.connect(db_path).close()
            self.assertFalse(validation_session_is_owned(db_path, "user-1"))
            self.assertFalse(validation_session_is_owned(os.path.join(temp_dir, "missing.db"), "user-1"))


class CsvFormulaSafetyTests(unittest.TestCase):
    def test_formula_prefixes_and_leading_controls_are_neutralized(self):
        for value in ("=1+1", "+SUM(A1:A2)", "-1+2", "@SUM(A1:A2)", " \t=1+1", "\t=1+1", "\r=1+1"):
            with self.subTest(value=value):
                self.assertEqual(spreadsheet_safe_cell(value), "'" + value)

    def test_regular_text_and_non_string_values_are_preserved(self):
        self.assertEqual(spreadsheet_safe_cell("ordinary text"), "ordinary text")
        self.assertEqual(spreadsheet_safe_cell("1.25"), "1.25")
        self.assertEqual(spreadsheet_safe_cell(-1), -1)

    def test_headers_and_export_rows_are_sanitized_too(self):
        self.assertEqual(spreadsheet_safe_header(["=Header"]), {"=Header": "'=Header"})
        self.assertEqual(
            spreadsheet_safe_row({"=Header": "=HYPERLINK(url)"}),
            {"=Header": "'=HYPERLINK(url)"},
        )


class CookieSessionSecurityTests(unittest.TestCase):
    @staticmethod
    def request():
        return Request({
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/auth/login",
            "raw_path": b"/api/auth/login",
            "query_string": b"",
            "headers": [],
            "client": ("192.0.2.10", 12345),
            "server": ("testserver", 80),
        })

    @staticmethod
    def mfa_request():
        return Request({
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/auth/mfa/verify",
            "raw_path": b"/api/auth/mfa/verify",
            "query_string": b"",
            "headers": [
                (b"cookie", b"sureshift_mfa_access=pending-access; sureshift_mfa_refresh=pending-refresh")
            ],
            "client": ("192.0.2.10", 12345),
            "server": ("testserver", 80),
        })

    def test_login_returns_no_tokens_and_sets_httponly_session_cookies(self):
        reset_auth_rate_limits()
        session = SimpleNamespace(
            access_token="access-secret",
            refresh_token="refresh-secret",
            expires_in=900,
            user=SimpleNamespace(
                id="user-1",
                email="user@example.com",
                user_metadata={"full_name": "Test User"},
            ),
        )
        response = Response()

        with patch("app.api.auth_routes.AuthService.login", return_value=session), patch(
            "app.api.auth_routes.AuthService.verified_totp_factors", return_value=[]
        ):
            body = login(LoginPayload(email="user@example.com", password="not-logged"), self.request(), response)

        cookie_headers = response.headers.getlist("set-cookie")
        self.assertNotIn("token", body)
        self.assertNotIn("refresh_token", body)
        self.assertIn(ACCESS_COOKIE_NAME, "\n".join(cookie_headers))
        self.assertIn(REFRESH_COOKIE_NAME, "\n".join(cookie_headers))
        self.assertIn(CSRF_COOKIE_NAME, "\n".join(cookie_headers))
        self.assertTrue(any(ACCESS_COOKIE_NAME in value and "HttpOnly" in value for value in cookie_headers))
        self.assertTrue(any(REFRESH_COOKIE_NAME in value and "HttpOnly" in value for value in cookie_headers))
        self.assertFalse(any(CSRF_COOKIE_NAME in value and "HttpOnly" in value for value in cookie_headers))

    def test_login_with_totp_does_not_issue_a_normal_session(self):
        reset_auth_rate_limits()
        session = SimpleNamespace(
            access_token="access-secret",
            refresh_token="refresh-secret",
            expires_in=900,
            user=SimpleNamespace(id="user-1", email="user@example.com", user_metadata={}),
        )
        factor = SimpleNamespace(id="factor-1", friendly_name="Phone")
        response = Response()

        with patch("app.api.auth_routes.AuthService.login", return_value=session), patch(
            "app.api.auth_routes.AuthService.verified_totp_factors", return_value=[factor]
        ):
            body = login(LoginPayload(email="user@example.com", password="not-logged"), self.request(), response)

        cookie_headers = response.headers.getlist("set-cookie")
        self.assertTrue(body["mfa_required"])
        self.assertNotIn("access_token", body)
        self.assertNotIn("refresh_token", body)
        self.assertTrue(any(MFA_PENDING_ACCESS_COOKIE_NAME in value and "HttpOnly" in value for value in cookie_headers))
        self.assertTrue(any(MFA_PENDING_REFRESH_COOKIE_NAME in value and "HttpOnly" in value for value in cookie_headers))
        self.assertTrue(any(ACCESS_COOKIE_NAME in value and "Max-Age=0" in value for value in cookie_headers))
        self.assertFalse(any(
            value.startswith(f"{ACCESS_COOKIE_NAME}=") and "Max-Age=900" in value
            for value in cookie_headers
        ))

    def test_mfa_verification_promotes_pending_session_to_normal_cookies(self):
        reset_auth_rate_limits()
        claims = base64.urlsafe_b64encode(json.dumps({"aal": "aal2"}).encode()).decode().rstrip("=")
        session = SimpleNamespace(
            access_token=f"header.{claims}.signature",
            refresh_token="aal2-refresh",
            expires_in=900,
            user=SimpleNamespace(id="user-1", email="user@example.com", user_metadata={}),
        )
        response = Response()

        with patch(
            "app.api.auth_routes.AuthService.verified_totp_factors",
            return_value=[SimpleNamespace(id="factor-1")],
        ), patch(
            "app.api.auth_routes.AuthService.challenge_and_verify_totp",
            return_value=session,
        ):
            body = verify_login_mfa(
                TotpVerifyPayload(factor_id="factor-1", code="123456"),
                self.mfa_request(),
                response,
            )

        cookie_headers = response.headers.getlist("set-cookie")
        self.assertEqual(body["user"]["id"], "user-1")
        self.assertTrue(any(ACCESS_COOKIE_NAME in value and f"header.{claims}.signature" in value for value in cookie_headers))
        self.assertTrue(any(REFRESH_COOKIE_NAME in value and "aal2-refresh" in value for value in cookie_headers))
        self.assertTrue(any(MFA_PENDING_ACCESS_COOKIE_NAME in value and "Max-Age=0" in value for value in cookie_headers))

    def test_login_rate_limit_is_applied(self):
        reset_auth_rate_limits()
        request = self.request()
        for _ in range(5):
            enforce_auth_rate_limit(request, "login", "user@example.com")
        with self.assertRaises(HTTPException) as raised:
            enforce_auth_rate_limit(request, "login", "user@example.com")
        self.assertEqual(raised.exception.status_code, 429)
        reset_auth_rate_limits()

    def test_origin_check_requires_an_explicit_allowed_origin(self):
        self.assertTrue(is_allowed_origin("http://localhost:4200"))
        self.assertFalse(is_allowed_origin("https://attacker.example"))
        self.assertFalse(is_allowed_origin(None))

    def test_authentication_uses_the_cookie_not_an_authorization_header(self):
        request = Request({
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/session",
            "raw_path": b"/api/session",
            "query_string": b"",
            "headers": [(b"authorization", b"Bearer javascript-visible-token")],
            "client": ("192.0.2.10", 12345),
            "server": ("testserver", 80),
        })
        with self.assertRaises(HTTPException) as raised:
            get_current_user(request)
        self.assertEqual(raised.exception.status_code, 401)

    def test_mfa_enrolled_users_require_an_aal2_token(self):
        claims = base64.urlsafe_b64encode(json.dumps({"aal": "aal1"}).encode()).decode().rstrip("=")
        token = f"header.{claims}.signature"
        user = SimpleNamespace(id="user-1")

        with patch("app.api.dependencies.auth._cached_user", return_value=(user, True)):
            with self.assertRaises(HTTPException) as raised:
                get_user_from_token(token)

        self.assertEqual(raised.exception.status_code, 403)

    def test_mfa_enrolled_users_can_use_an_aal2_token(self):
        claims = base64.urlsafe_b64encode(json.dumps({"aal": "aal2"}).encode()).decode().rstrip("=")
        token = f"header.{claims}.signature"
        user = SimpleNamespace(id="user-1")

        with patch("app.api.dependencies.auth._cached_user", return_value=(user, True)):
            self.assertIs(get_user_from_token(token), user)

    def test_verified_totp_factor_is_detected_from_verified_supabase_user(self):
        claims = base64.urlsafe_b64encode(json.dumps({"aal": "aal1"}).encode()).decode().rstrip("=")
        token = f"header.{claims}.signature"
        user = SimpleNamespace(
            id="user-1",
            factors=[SimpleNamespace(factor_type="totp", status="verified")],
        )

        with patch("app.api.dependencies.auth._cached_user", return_value=None), patch(
            "app.api.dependencies.auth.call_with_retry",
            return_value=SimpleNamespace(user=user),
        ):
            with self.assertRaises(HTTPException) as raised:
                get_user_from_token(token)

        self.assertEqual(raised.exception.status_code, 403)

    def test_users_without_verified_totp_keep_aal1_access(self):
        claims = base64.urlsafe_b64encode(json.dumps({"aal": "aal1"}).encode()).decode().rstrip("=")
        token = f"header.{claims}.signature"
        user = SimpleNamespace(id="user-1", factors=[])

        with patch("app.api.dependencies.auth._cached_user", return_value=None), patch(
            "app.api.dependencies.auth.call_with_retry",
            return_value=SimpleNamespace(user=user),
        ):
            self.assertIs(get_user_from_token(token), user)

    def test_csrf_requires_matching_cookie_and_header(self):
        self.assertTrue(csrf_tokens_match("same-token", "same-token"))
        self.assertFalse(csrf_tokens_match("cookie-token", "header-token"))
        self.assertFalse(csrf_tokens_match("", "header-token"))

    def test_log_redaction_masks_oauth_tokens_and_secret_fields(self):
        message = 'Authorization: Bearer abc.def; "refresh_token":"refresh-secret"; client_secret=secret'
        redacted = redact_sensitive_text(message)
        self.assertNotIn("abc.def", redacted)
        self.assertNotIn("refresh-secret", redacted)
        self.assertNotIn("client_secret=secret", redacted)


if __name__ == "__main__":
    unittest.main()
