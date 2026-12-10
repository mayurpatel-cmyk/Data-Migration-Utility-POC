import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from openpyxl import Workbook

from app.api import migration_routes


class StagedMigrationFileTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.upload_root_patch = patch.object(
            migration_routes,
            "BASE_MIGRATION_UPLOAD_DIR",
            self.temp_dir.name,
        )
        self.upload_root_patch.start()

    def tearDown(self):
        self.upload_root_patch.stop()
        self.temp_dir.cleanup()

    def test_csv_inspection_and_row_read_preserve_quoted_values(self):
        path = os.path.join(self.temp_dir.name, "records.csv")
        with open(path, "w", encoding="utf-8-sig", newline="") as output:
            output.write('Name,Note\nAda,"one, two"\nGrace,"line 1\nline 2"\n')

        inspected = migration_routes._inspect_migration_file(path, ".csv")
        records = migration_routes._read_migration_file_rows(path, ".csv", "Sheet1")

        self.assertEqual(inspected["headersMap"]["Sheet1"], ["Name", "Note"])
        self.assertEqual(inspected["sampleRows"]["Sheet1"][0]["Note"], "one, two")
        self.assertIsNone(inspected["rowCounts"]["Sheet1"])
        self.assertEqual(records[1]["Note"], "line 1\nline 2")

    def test_xlsx_reads_only_selected_sheet_rows(self):
        path = os.path.join(self.temp_dir.name, "records.xlsx")
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Contacts"
        worksheet.append(["Name", "Email"])
        worksheet.append(["Ada", "ada@example.com"])
        workbook.create_sheet("Ignore")
        workbook.save(path)

        inspected = migration_routes._inspect_migration_file(path, ".xlsx")
        records = migration_routes._read_migration_file_rows(path, ".xlsx", "Contacts")

        self.assertEqual(inspected["sheets"], ["Contacts", "Ignore"])
        self.assertEqual(inspected["headersMap"]["Contacts"], ["Name", "Email"])
        self.assertEqual(records, [{"Name": "Ada", "Email": "ada@example.com"}])
        with self.assertRaises(ValueError):
            migration_routes._read_migration_file_rows(path, ".xlsx", "Missing")

    def test_staged_file_reference_is_scoped_to_its_owner(self):
        user_id = "user-1"
        upload_id = "a" * 32
        upload_dir = migration_routes._migration_upload_dir(user_id)
        os.makedirs(upload_dir)
        file_path = os.path.join(upload_dir, f"{upload_id}.csv")
        with open(file_path, "w", encoding="utf-8") as output:
            output.write("Name\nAda\n")
        with open(os.path.join(upload_dir, f"{upload_id}.json"), "w", encoding="utf-8") as output:
            json.dump({"extension": ".csv"}, output)

        self.assertEqual(
            migration_routes._migration_upload_paths(user_id, upload_id),
            (file_path, ".csv"),
        )
        with self.assertRaises(HTTPException) as raised:
            migration_routes._migration_upload_paths("another-user", upload_id)
        self.assertEqual(raised.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
