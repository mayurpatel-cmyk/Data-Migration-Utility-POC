import os
import tempfile
import time
import unittest

from app.services.staging_cleanup_service import cleanup_stale_staging_databases


class MigrationUploadCleanupTests(unittest.TestCase):
    def test_removes_expired_upload_and_preserves_recent_upload(self):
        with tempfile.TemporaryDirectory() as base_dir:
            uploads_dir = os.path.join(base_dir, "migration_uploads", "user-hash")
            os.makedirs(uploads_dir)
            expired_id = "a" * 32
            recent_id = "b" * 32
            expired_paths = [
                os.path.join(uploads_dir, f"{expired_id}.json"),
                os.path.join(uploads_dir, f"{expired_id}.csv"),
            ]
            recent_paths = [
                os.path.join(uploads_dir, f"{recent_id}.json"),
                os.path.join(uploads_dir, f"{recent_id}.xlsx"),
            ]
            for path in expired_paths + recent_paths:
                with open(path, "w", encoding="utf-8") as output:
                    output.write("staged")

            old_timestamp = time.time() - 2 * 3600
            for path in expired_paths:
                os.utime(path, (old_timestamp, old_timestamp))

            result = cleanup_stale_staging_databases(base_dir, max_age_hours=1)

            self.assertEqual(result["deleted"], 2)
            self.assertTrue(all(not os.path.exists(path) for path in expired_paths))
            self.assertTrue(all(os.path.exists(path) for path in recent_paths))

    def test_removes_expired_validation_result_database(self):
        with tempfile.TemporaryDirectory() as base_dir:
            results_dir = os.path.join(base_dir, "validation_results", "user-hash")
            os.makedirs(results_dir)
            expired_path = os.path.join(results_dir, f"{'c' * 32}.db")
            recent_path = os.path.join(results_dir, f"{'d' * 32}.db")
            for path in (expired_path, recent_path):
                with open(path, "w", encoding="utf-8") as output:
                    output.write("validation results")

            old_timestamp = time.time() - 2 * 3600
            os.utime(expired_path, (old_timestamp, old_timestamp))

            result = cleanup_stale_staging_databases(base_dir, max_age_hours=1)

            self.assertEqual(result["deleted"], 1)
            self.assertFalse(os.path.exists(expired_path))
            self.assertTrue(os.path.exists(recent_path))


if __name__ == "__main__":
    unittest.main()
