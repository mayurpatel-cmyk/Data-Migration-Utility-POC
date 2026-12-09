import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.services import oauth_state_store
from app.services.validation_session_access import (
    set_validation_session_owner,
    validation_session_is_owned,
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


if __name__ == "__main__":
    unittest.main()
