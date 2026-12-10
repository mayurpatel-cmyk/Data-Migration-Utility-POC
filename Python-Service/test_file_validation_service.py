import json
import os
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from app.services import file_validation_service as validation_service
from app.utils.csv_safety import normalize_spreadsheet_headers


class StagedValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.upload_dir = os.path.join(self.temp_dir.name, "uploads")
        self.results_dir = os.path.join(self.temp_dir.name, "results")
        self.upload_patch = patch.object(validation_service, "BASE_UPLOAD_DIR", self.upload_dir)
        self.results_patch = patch.object(validation_service, "BASE_RESULTS_DIR", self.results_dir)
        self.upload_patch.start()
        self.results_patch.start()

    def tearDown(self):
        self.results_patch.stop()
        self.upload_patch.stop()
        self.temp_dir.cleanup()

    def _stage_csv(self, content):
        user_id = "validation-test-user"
        file_id = "a" * 32
        user_dir = os.path.join(self.upload_dir, validation_service._user_key(user_id))
        os.makedirs(user_dir)
        with open(os.path.join(user_dir, f"{file_id}.csv"), "w", encoding="utf-8", newline="") as output:
            output.write(content)
        with open(os.path.join(user_dir, f"{file_id}.json"), "w", encoding="utf-8") as output:
            json.dump({"extension": ".csv", "originalName": "records.csv"}, output)
        return user_id, file_id

    def test_validates_all_rows_and_paginates_errors_from_disk(self):
        rows = ["Name,Other"] + [f",value-{index}" for index in range(60)]
        user_id, file_id = self._stage_csv("\n".join(rows) + "\n")

        result = validation_service.validate_staged_file(
            user_id,
            file_id,
            {
                "targetCrmId": "unknown-crm",
                "mappings": [{"csvField": "Name", "targetField": "Name", "isRequired": True}],
            },
        )

        self.assertEqual(result["stats"], {"total": 60, "valid": 0, "invalid": 60, "duplicates": 0})
        self.assertEqual(len(result["invalidRecords"]), 50)
        page = validation_service.get_invalid_page(user_id, result["validationId"], 50, 50)
        self.assertEqual(page["total"], 60)
        self.assertEqual(len(page["records"]), 10)
        self.assertEqual(page["records"][0]["rowNumber"], 52)

    def test_detects_duplicates_and_builds_clean_staged_csv(self):
        user_id, file_id = self._stage_csv("Name\nAda\nGrace\nAda\n")

        result = validation_service.validate_staged_file(
            user_id,
            file_id,
            {"targetCrmId": "unknown-crm", "mappings": []},
        )

        self.assertEqual(result["stats"], {"total": 3, "valid": 2, "invalid": 1, "duplicates": 1})
        invalid_page = validation_service.get_invalid_page(user_id, result["validationId"], 0, 50)
        self.assertEqual(invalid_page["records"][0]["rowNumber"], 4)

        clean_path = os.path.join(
            self.upload_dir,
            validation_service._user_key(user_id),
            f"{result['cleanFileId']}.csv",
        )
        with open(clean_path, "r", encoding="utf-8-sig") as source:
            self.assertEqual(source.read().splitlines(), ["Name", "Ada", "Grace"])

    def test_detects_exact_duplicates_across_validation_chunks(self):
        rows = ["Name", "repeat"] + [f"record-{index}" for index in range(validation_service.CHUNK_SIZE - 1)] + ["repeat"]
        user_id, file_id = self._stage_csv("\n".join(rows) + "\n")

        result = validation_service.validate_staged_file(
            user_id,
            file_id,
            {"targetCrmId": "unknown-crm", "mappings": []},
        )

        self.assertEqual(result["stats"]["total"], validation_service.CHUNK_SIZE + 1)
        self.assertEqual(result["stats"]["invalid"], 1)
        self.assertEqual(result["stats"]["duplicates"], 1)
        errors = validation_service.get_invalid_page(user_id, result["validationId"], 0, 10)["records"]
        self.assertEqual(errors[0]["rowNumber"], validation_service.CHUNK_SIZE + 2)

    def test_detects_unique_field_duplicates_across_validation_chunks(self):
        rows = ["Name,Note", "Ada,first"]
        rows.extend(f"Person-{index},note-{index}" for index in range(validation_service.CHUNK_SIZE - 1))
        rows.append("Ada,last")
        user_id, file_id = self._stage_csv("\n".join(rows) + "\n")

        result = validation_service.validate_staged_file(
            user_id,
            file_id,
            {
                "targetCrmId": "salesforce",
                "mappings": [{"csvField": "Name", "sfField": "Name"}],
                "sfRules": {"Name": {"type": "string", "unique": True}},
            },
        )

        self.assertEqual(result["stats"]["total"], validation_service.CHUNK_SIZE + 1)
        self.assertEqual(result["stats"]["invalid"], 2)
        self.assertEqual(result["stats"]["duplicates"], 2)

    def test_revalidation_updates_persisted_records_and_clean_file(self):
        user_id, file_id = self._stage_csv("Name,Other\n,value-1\n,value-2\n")
        result = validation_service.validate_staged_file(
            user_id,
            file_id,
            {
                "targetCrmId": "unknown-crm",
                "mappings": [{"csvField": "Name", "targetField": "Name", "isRequired": True}],
            },
        )

        updated = validation_service.revalidate_records(
            user_id,
            result["validationId"],
            [{"Name": "Fixed", "Other": "value-1", "_originalRowNumber": 2}],
        )

        self.assertEqual(updated["stats"], {"total": 2, "valid": 1, "invalid": 1, "duplicates": 0})
        errors = validation_service.get_invalid_page(user_id, result["validationId"], 0, 10)["records"]
        self.assertEqual(errors[0]["rowNumber"], 3)

        clean_path = os.path.join(
            self.upload_dir,
            validation_service._user_key(user_id),
            f"{result['cleanFileId']}.csv",
        )
        with open(clean_path, "r", encoding="utf-8-sig") as source:
            self.assertEqual(source.read().splitlines(), ["Name,Other", "Fixed,value-1"])

    def test_validates_xlsx_and_keeps_duplicate_headers_distinct(self):
        user_id = "xlsx-validation-user"
        file_id = "b" * 32
        user_dir = os.path.join(self.upload_dir, validation_service._user_key(user_id))
        os.makedirs(user_dir)
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Contacts"
        worksheet.append(["Name", "Name", "Note"])
        worksheet.append(["Ada", "Lovelace", "row"])
        workbook.save(os.path.join(user_dir, f"{file_id}.xlsx"))
        with open(os.path.join(user_dir, f"{file_id}.json"), "w", encoding="utf-8") as output:
            json.dump({"extension": ".xlsx", "originalName": "contacts.xlsx"}, output)

        result = validation_service.validate_staged_file(
            user_id,
            file_id,
            {"targetCrmId": "unknown", "sheetName": "Contacts", "mappings": []},
        )

        self.assertEqual(result["stats"]["total"], 1)
        self.assertEqual(result["validRecords"], [{"Name": "Ada", "Name_2": "Lovelace", "Note": "row"}])
        self.assertEqual(normalize_spreadsheet_headers(["", "Name", "Name"]), ["Unnamed_0", "Name", "Name_2"])


if __name__ == "__main__":
    unittest.main()
