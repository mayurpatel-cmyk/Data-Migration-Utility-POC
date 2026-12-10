import csv
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterator

from fastapi import HTTPException
from openpyxl import load_workbook

from app.services.validation_session_access import set_validation_session_owner
from app.services.validator_service import process_validation_batch
from app.utils.csv_safety import (
    normalize_spreadsheet_headers,
    spreadsheet_safe_cell,
    spreadsheet_safe_header,
)


BASE_STAGING_DIR = os.path.join(os.getcwd(), "SureShift_staging_databases")
BASE_UPLOAD_DIR = os.path.join(BASE_STAGING_DIR, "migration_uploads")
BASE_RESULTS_DIR = os.path.join(BASE_STAGING_DIR, "validation_results")
PREVIEW_LIMIT = 50
CHUNK_SIZE = 2000
MAX_UPLOAD_BYTES = int(os.getenv("SURESHIFT_MAX_MIGRATION_UPLOAD_BYTES", str(2 * 1024 * 1024 * 1024)))
UPLOAD_CHUNK_BYTES = 1024 * 1024
logger = logging.getLogger(__name__)


def _user_key(user_id: str) -> str:
    return hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()


async def stage_validation_upload(
    user_id: str,
    file_name: str,
    read_chunk: Callable[[int], Awaitable[bytes]],
) -> str:
    safe_name = os.path.basename((file_name or "upload.csv").replace("\\", "/"))
    extension = os.path.splitext(safe_name)[1].lower()
    if extension not in (".csv", ".xlsx"):
        raise HTTPException(status_code=400, detail="Upload a UTF-8 CSV or .xlsx file. Legacy .xls files are not supported.")

    upload_id = uuid.uuid4().hex
    upload_dir = os.path.join(BASE_UPLOAD_DIR, _user_key(user_id))
    os.makedirs(upload_dir, exist_ok=True)
    file_path = os.path.join(upload_dir, f"{upload_id}{extension}")
    metadata_path = os.path.join(upload_dir, f"{upload_id}.json")
    size_bytes = 0

    try:
        with open(file_path, "wb") as target:
            while True:
                chunk = await read_chunk(UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                size_bytes += len(chunk)
                if size_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit.",
                    )
                target.write(chunk)

        with open(metadata_path, "w", encoding="utf-8") as output:
            json.dump({
                "extension": extension,
                "originalName": safe_name,
                "sizeBytes": size_bytes,
                "createdAt": datetime.now(timezone.utc).timestamp(),
            }, output)
        return upload_id
    except Exception:
        for candidate in (file_path, metadata_path):
            if os.path.exists(candidate):
                os.remove(candidate)
        raise


def _uploaded_file(user_id: str, file_id: str) -> tuple[str, str, dict]:
    if not isinstance(file_id, str) or not re.fullmatch(r"[a-f0-9]{32}", file_id):
        raise HTTPException(status_code=400, detail="Invalid uploaded file reference.")

    upload_dir = os.path.join(BASE_UPLOAD_DIR, _user_key(user_id))
    metadata_path = os.path.join(upload_dir, f"{file_id}.json")
    if not os.path.isfile(metadata_path):
        raise HTTPException(status_code=404, detail="Uploaded file was not found or has expired.")

    try:
        with open(metadata_path, "r", encoding="utf-8") as source:
            metadata = json.load(source)
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=410, detail="Uploaded file metadata is unavailable.")

    extension = metadata.get("extension")
    if extension not in (".csv", ".xlsx"):
        raise HTTPException(status_code=415, detail="Only UTF-8 CSV and .xlsx files are supported.")

    path = os.path.join(upload_dir, f"{file_id}{extension}")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Uploaded file was not found or has expired.")
    os.utime(metadata_path, None)
    os.utime(path, None)
    return path, extension, metadata


def _is_empty_row(row) -> bool:
    return not any(value is not None and str(value).strip() for value in row)


def _iter_records(path: str, extension: str, sheet_name: str) -> Iterator[tuple[int, dict]]:
    if extension == ".csv":
        with open(path, "r", encoding="utf-8-sig", newline="") as source:
            rows = csv.reader(source)
            raw_headers = next(rows, None)
            if not raw_headers:
                raise ValueError("The CSV file is empty or has no header row.")
            headers = normalize_spreadsheet_headers(raw_headers)
            for row_number, row in enumerate(rows, start=2):
                if _is_empty_row(row):
                    continue
                record = {
                    header: row[index] if index < len(row) else None
                    for index, header in enumerate(headers)
                }
                record["_originalRowNumber"] = row_number
                yield row_number, record
        return

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            raise ValueError(f"Sheet '{sheet_name}' was not found in the uploaded workbook.")
        rows = workbook[sheet_name].iter_rows(values_only=True)
        raw_headers = next(rows, ())
        headers = normalize_spreadsheet_headers(raw_headers)
        for row_number, row in enumerate(rows, start=2):
            if _is_empty_row(row):
                continue
            record = {
                header: row[index] if index < len(row) else None
                for index, header in enumerate(headers)
            }
            record["_originalRowNumber"] = row_number
            yield row_number, record
    finally:
        workbook.close()


def _insert_results(connection: sqlite3.Connection, result: dict, row_numbers: list[int]) -> None:
    invalid_rows = []
    invalid_row_numbers = set()
    for item in result.get("invalidRecords", []):
        row_number = int(item.get("rowNumber") or 0)
        original = item.get("originalRow", {})
        original.pop("_originalRowNumber", None)
        invalid_row_numbers.add(row_number)
        invalid_rows.append((row_number, 0, json.dumps(original, default=str), str(item.get("errors", ""))))

    valid_row_numbers = [number for number in row_numbers if number not in invalid_row_numbers]
    valid_rows = [
        (row_number, 1, json.dumps(record, default=str), "")
        for row_number, record in zip(valid_row_numbers, result.get("validRecords", []))
    ]

    connection.executemany(
        "INSERT INTO records (row_number, is_valid, data, errors) VALUES (?, ?, ?, ?)",
        valid_rows + invalid_rows,
    )


def _detect_cross_chunk_duplicates(
    connection: sqlite3.Connection,
    records: list[dict],
    result: dict,
    row_numbers: list[int],
) -> None:
    current = []
    for row_number, record in zip(row_numbers, records):
        source_record = {
            key: value for key, value in record.items()
            if key != "_originalRowNumber"
        }
        signature = hashlib.sha256(
            json.dumps(source_record, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        current.append((signature, row_number))

    connection.execute(
        "CREATE TEMP TABLE IF NOT EXISTS current_signatures "
        "(signature TEXT PRIMARY KEY, row_number INTEGER NOT NULL)"
    )
    connection.execute("DELETE FROM current_signatures")
    connection.executemany(
        "INSERT OR IGNORE INTO current_signatures (signature, row_number) VALUES (?, ?)",
        current,
    )
    prior_duplicates = connection.execute(
        "SELECT current.row_number FROM current_signatures current "
        "JOIN seen_records seen ON seen.signature = current.signature"
    ).fetchall()
    duplicate_numbers = {int(row[0]) for row in prior_duplicates}
    if not duplicate_numbers:
        connection.execute(
            "INSERT OR IGNORE INTO seen_records (signature) "
            "SELECT signature FROM current_signatures"
        )
        return

    invalid_by_number = {
        int(item["rowNumber"]): item
        for item in result.get("invalidRecords", [])
        if item.get("rowNumber") is not None
    }
    valid_numbers = [number for number in row_numbers if number not in invalid_by_number]
    valid_by_number = dict(zip(valid_numbers, result.get("validRecords", [])))

    for row_number in duplicate_numbers:
        message = "[Row: Duplicate Record found earlier in this file.] "
        if row_number in invalid_by_number:
            invalid_by_number[row_number]["errors"] += message
        else:
            record = valid_by_number.pop(row_number, {})
            result.setdefault("invalidRecords", []).append({
                "rowNumber": row_number,
                "originalRow": record,
                "errors": message.strip(),
            })

    result["validRecords"] = list(valid_by_number.values())
    connection.execute(
        "INSERT OR IGNORE INTO seen_records (signature) "
        "SELECT signature FROM current_signatures"
    )


def _detect_cross_chunk_unique_values(
    connection: sqlite3.Connection,
    records: list[dict],
    result: dict,
    row_numbers: list[int],
    mappings: list[dict],
    target_rules: dict,
    target_crm: str,
    dedupe_key: str,
) -> None:
    crm = (target_crm or "").lower()
    unique_mappings = []
    for mapping in mappings:
        target_field = mapping.get("sfField") or mapping.get("targetField")
        source_field = mapping.get("csvField") or mapping.get("sourceField")
        rules = target_rules.get(target_field, {})
        is_unique = rules.get("unique", False)
        if crm == "salesforce":
            is_unique = is_unique or rules.get("externalId", False)
        elif crm in ("hubspot", "zendesk", "zoho"):
            is_unique = is_unique or target_field == dedupe_key
        if source_field and target_field and is_unique:
            unique_mappings.append((source_field, target_field))

    if not unique_mappings:
        return

    connection.execute(
        "CREATE TEMP TABLE IF NOT EXISTS current_unique_values "
        "(field_name TEXT NOT NULL, value TEXT NOT NULL, row_number INTEGER NOT NULL, "
        "PRIMARY KEY(field_name, value, row_number))"
    )
    connection.execute("DELETE FROM current_unique_values")
    current_values = []
    messages = {}
    for row_number, record in zip(row_numbers, records):
        for source_field, target_field in unique_mappings:
            raw_value = record.get(source_field)
            if raw_value is None:
                continue
            value = str(raw_value).strip().lower()
            if value in ("", "none", "<na>", "nat", "nan"):
                continue
            current_values.append((target_field, value, row_number))
            messages.setdefault((target_field, value), f"[{source_field}: Duplicate value found across the file.] ")

    if not current_values:
        return

    connection.executemany(
        "INSERT OR IGNORE INTO current_unique_values (field_name, value, row_number) VALUES (?, ?, ?)",
        current_values,
    )
    duplicate_values = connection.execute(
        "SELECT DISTINCT current.field_name, current.value "
        "FROM current_unique_values current "
        "WHERE EXISTS (SELECT 1 FROM seen_unique_values seen "
        "WHERE seen.field_name = current.field_name AND seen.value = current.value)"
    ).fetchall()
    if not duplicate_values:
        connection.execute(
            "INSERT OR IGNORE INTO seen_unique_values (field_name, value, row_number) "
            "SELECT field_name, value, row_number FROM current_unique_values"
        )
        return

    duplicate_current_messages = {}
    for field_name, value in duplicate_values:
        message = messages.get((field_name, value), f"[{field_name}: Duplicate value found across the file.] ")
        connection.execute(
            "UPDATE records SET is_valid = 0, errors = errors || ? "
            "WHERE row_number IN (SELECT row_number FROM seen_unique_values "
            "WHERE field_name = ? AND value = ?)",
            (message, field_name, value),
        )
        current_rows = connection.execute(
            "SELECT row_number FROM current_unique_values WHERE field_name = ? AND value = ?",
            (field_name, value),
        ).fetchall()
        for (row_number,) in current_rows:
            duplicate_current_messages.setdefault(row_number, set()).add(message)

    invalid_by_number = {
        int(item["rowNumber"]): item
        for item in result.get("invalidRecords", [])
        if item.get("rowNumber") is not None
    }
    valid_numbers = [number for number in row_numbers if number not in invalid_by_number]
    valid_by_number = dict(zip(valid_numbers, result.get("validRecords", [])))
    for row_number, row_messages in duplicate_current_messages.items():
        message = "".join(sorted(row_messages))
        if row_number in invalid_by_number:
            invalid_by_number[row_number]["errors"] += message
        else:
            record = valid_by_number.pop(row_number, {})
            result.setdefault("invalidRecords", []).append({
                "rowNumber": row_number,
                "originalRow": record,
                "errors": message.strip(),
            })

    result["validRecords"] = list(valid_by_number.values())
    connection.execute(
        "INSERT OR IGNORE INTO seen_unique_values (field_name, value, row_number) "
        "SELECT field_name, value, row_number FROM current_unique_values"
    )


def _read_stats(connection: sqlite3.Connection, total: int) -> dict:
    valid = connection.execute("SELECT COUNT(*) FROM records WHERE is_valid = 1").fetchone()[0]
    invalid = connection.execute("SELECT COUNT(*) FROM records WHERE is_valid = 0").fetchone()[0]
    duplicates = connection.execute(
        "SELECT COUNT(*) FROM records WHERE errors LIKE '%Duplicate%'"
    ).fetchone()[0]
    return {"total": total, "valid": valid, "invalid": invalid, "duplicates": duplicates}


def _write_clean_file(connection: sqlite3.Connection, headers: list[str], user_id: str, file_name: str, file_id: str) -> None:
    upload_dir = os.path.join(BASE_UPLOAD_DIR, _user_key(user_id))
    os.makedirs(upload_dir, exist_ok=True)
    path = os.path.join(upload_dir, f"{file_id}.csv")
    temporary_path = f"{path}.tmp"
    with open(temporary_path, "w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        cursor = connection.execute(
            "SELECT data FROM records WHERE is_valid = 1 ORDER BY row_number"
        )
        while True:
            rows = cursor.fetchmany(CHUNK_SIZE)
            if not rows:
                break
            for (record_json,) in rows:
                writer.writerow(json.loads(record_json))
    os.replace(temporary_path, path)
    metadata = {
        "extension": ".csv",
        "originalName": f"Cleaned_{os.path.basename(file_name)}",
        "createdAt": datetime.now(timezone.utc).timestamp(),
    }
    with open(os.path.join(upload_dir, f"{file_id}.json"), "w", encoding="utf-8") as output:
        json.dump(metadata, output)


def _page_invalid_records(connection: sqlite3.Connection, offset: int, limit: int) -> list[dict]:
    rows = connection.execute(
        "SELECT row_number, data, errors FROM records "
        "WHERE is_valid = 0 ORDER BY row_number LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return [
        {"rowNumber": row_number, "originalRow": json.loads(data), "errors": errors}
        for row_number, data, errors in rows
    ]


def _result_path(user_id: str, validation_id: str) -> str:
    if not isinstance(validation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", validation_id):
        raise HTTPException(status_code=400, detail="Invalid validation reference.")
    return os.path.join(BASE_RESULTS_DIR, _user_key(user_id), f"{validation_id}.db")


def _owned_result(user_id: str, validation_id: str) -> tuple[str, sqlite3.Connection]:
    path = _result_path(user_id, validation_id)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Validation results were not found or have expired.")
    os.utime(path, None)
    connection = sqlite3.connect(path)
    owner = connection.execute(
        "SELECT value FROM session_meta WHERE key = 'owner_user_id'"
    ).fetchone()
    if not owner or owner[0] != str(user_id):
        connection.close()
        raise HTTPException(status_code=404, detail="Validation results were not found or have expired.")
    return path, connection


def validate_staged_file(user_id: str, file_id: str, config: dict) -> dict:
    path, extension, metadata = _uploaded_file(user_id, file_id)
    mappings = config.get("mappings") or []
    target_rules = config.get("sfRules") or {}
    target_crm = config.get("targetCrmId", "salesforce")
    if not isinstance(mappings, list) or not all(isinstance(item, dict) for item in mappings):
        raise HTTPException(status_code=400, detail="Validation mappings must be a list of field mappings.")
    if not isinstance(target_rules, dict):
        raise HTTPException(status_code=400, detail="Target field rules must be an object.")
    if not isinstance(target_crm, str):
        raise HTTPException(status_code=400, detail="Target CRM identifier must be text.")
    dedupe_key = config.get("dedupeKey", "")
    sheet_name = config.get("sheetName") or "Sheet1"

    if extension == ".csv":
        with open(path, "r", encoding="utf-8-sig", newline="") as source:
            raw_headers = next(csv.reader(source), None)
        if not raw_headers:
            raise HTTPException(status_code=400, detail="The CSV file is empty or has no header row.")
        headers = normalize_spreadsheet_headers(raw_headers)
    else:
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            if sheet_name not in workbook.sheetnames:
                raise HTTPException(status_code=400, detail=f"Sheet '{sheet_name}' was not found.")
            headers = normalize_spreadsheet_headers(next(workbook[sheet_name].iter_rows(min_row=1, max_row=1, values_only=True), ()))
        finally:
            workbook.close()

    validation_id = uuid.uuid4().hex
    clean_file_id = uuid.uuid4().hex
    result_dir = os.path.join(BASE_RESULTS_DIR, _user_key(user_id))
    os.makedirs(result_dir, exist_ok=True)
    db_path = os.path.join(result_dir, f"{validation_id}.db")
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute(
        "CREATE TABLE session_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE records (row_number INTEGER PRIMARY KEY, is_valid INTEGER NOT NULL, data TEXT NOT NULL, errors TEXT NOT NULL)"
    )
    connection.execute("CREATE TABLE seen_records (signature TEXT PRIMARY KEY)")
    connection.execute(
        "CREATE TABLE seen_unique_values "
        "(field_name TEXT NOT NULL, value TEXT NOT NULL, row_number INTEGER NOT NULL, "
        "PRIMARY KEY(field_name, value, row_number))"
    )
    connection.execute(
        "CREATE INDEX seen_unique_lookup ON seen_unique_values(field_name, value)"
    )
    set_validation_session_owner(connection, user_id)
    connection.execute("CREATE INDEX records_state_row ON records(is_valid, row_number)")

    chunk = []
    row_numbers = []
    total = 0
    chunks_since_commit = 0
    try:
        for row_number, record in _iter_records(path, extension, sheet_name):
            chunk.append(record)
            row_numbers.append(row_number)
            total += 1
            if total % 100_000 == 0:
                logger.info("Validation %s has read %s records", validation_id, total)
            if len(chunk) >= CHUNK_SIZE:
                result = process_validation_batch(
                    chunk, mappings, dedupe_key, target_rules, "", target_crm
                )
                _detect_cross_chunk_duplicates(connection, chunk, result, row_numbers)
                _detect_cross_chunk_unique_values(
                    connection, chunk, result, row_numbers, mappings, target_rules, target_crm, dedupe_key
                )
                _insert_results(connection, result, row_numbers)
                chunks_since_commit += 1
                if chunks_since_commit >= 10:
                    connection.commit()
                    chunks_since_commit = 0
                chunk, row_numbers = [], []

        if chunk:
            result = process_validation_batch(
                chunk, mappings, dedupe_key, target_rules, "", target_crm
            )
            _detect_cross_chunk_duplicates(connection, chunk, result, row_numbers)
            _detect_cross_chunk_unique_values(
                connection, chunk, result, row_numbers, mappings, target_rules, target_crm, dedupe_key
            )
            _insert_results(connection, result, row_numbers)
        connection.commit()

        stats = _read_stats(connection, total)
        meta = {
            "stats": stats,
            "headers": headers,
            "cleanFileId": clean_file_id,
            "fileName": metadata.get("originalName", "upload.csv"),
            "config": config,
            "sheetName": sheet_name,
        }
        connection.executemany(
            "INSERT OR REPLACE INTO session_meta (key, value) VALUES (?, ?)",
            [(key, json.dumps(value, default=str)) for key, value in meta.items()],
        )
        connection.commit()
        _write_clean_file(connection, headers, user_id, meta["fileName"], clean_file_id)
        logger.info(
            "Validation %s complete: total=%s valid=%s invalid=%s",
            validation_id,
            stats["total"],
            stats["valid"],
            stats["invalid"],
        )
        return {
            "validationId": validation_id,
            "cleanFileId": clean_file_id,
            "fileName": meta["fileName"],
            "stats": stats,
            "validRecords": [
                json.loads(row[0])
                for row in connection.execute(
                    "SELECT data FROM records WHERE is_valid = 1 ORDER BY row_number LIMIT ?",
                    (PREVIEW_LIMIT,),
                )
            ],
            "invalidRecords": _page_invalid_records(connection, 0, PREVIEW_LIMIT),
            "invalidRecordsPageSize": PREVIEW_LIMIT,
        }
    except Exception:
        connection.close()
        for candidate in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
            if os.path.exists(candidate):
                os.remove(candidate)
        clean_dir = os.path.join(BASE_UPLOAD_DIR, _user_key(user_id))
        for candidate in (
            os.path.join(clean_dir, f"{clean_file_id}.csv"),
            os.path.join(clean_dir, f"{clean_file_id}.json"),
            os.path.join(clean_dir, f"{clean_file_id}.csv.tmp"),
        ):
            if os.path.exists(candidate):
                os.remove(candidate)
        raise
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def get_invalid_page(user_id: str, validation_id: str, offset: int, limit: int) -> dict:
    _, connection = _owned_result(user_id, validation_id)
    try:
        total = connection.execute(
            "SELECT COUNT(*) FROM records WHERE is_valid = 0"
        ).fetchone()[0]
        return {"total": total, "records": _page_invalid_records(connection, offset, limit)}
    finally:
        connection.close()


def revalidate_records(user_id: str, validation_id: str, records: list[dict]) -> dict:
    _, connection = _owned_result(user_id, validation_id)
    try:
        if not all(isinstance(record, dict) for record in records):
            raise HTTPException(status_code=400, detail="Edited validation records must be objects.")
        row_numbers = [int(record.get("_originalRowNumber", record.get("rowNumber", 0))) for record in records]
        config = json.loads(connection.execute(
            "SELECT value FROM session_meta WHERE key = 'config'"
        ).fetchone()[0])
        connection.executemany(
            "DELETE FROM seen_unique_values WHERE row_number = ?",
            [(row_number,) for row_number in row_numbers],
        )
        chunk_result = process_validation_batch(
            records,
            config.get("mappings") or [],
            config.get("dedupeKey", ""),
            config.get("sfRules") or {},
            "",
            config.get("targetCrmId", "salesforce"),
        )
        _detect_cross_chunk_unique_values(
            connection,
            records,
            chunk_result,
            row_numbers,
            config.get("mappings") or [],
            config.get("sfRules") or {},
            config.get("targetCrmId", "salesforce"),
            config.get("dedupeKey", ""),
        )
        connection.executemany(
            "DELETE FROM records WHERE row_number = ?",
            [(row_number,) for row_number in row_numbers],
        )
        _insert_results(connection, chunk_result, row_numbers)
        connection.commit()

        total = connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        stats = _read_stats(connection, total)
        connection.execute(
            "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('stats', ?)",
            (json.dumps(stats),),
        )
        connection.commit()

        headers = json.loads(connection.execute(
            "SELECT value FROM session_meta WHERE key = 'headers'"
        ).fetchone()[0])
        clean_file_id = json.loads(connection.execute(
            "SELECT value FROM session_meta WHERE key = 'cleanFileId'"
        ).fetchone()[0])
        file_name = json.loads(connection.execute(
            "SELECT value FROM session_meta WHERE key = 'fileName'"
        ).fetchone()[0])
        _write_clean_file(connection, headers, user_id, file_name, clean_file_id)
        return {
            "stats": stats,
            "invalidRecords": _page_invalid_records(connection, 0, PREVIEW_LIMIT),
            "invalidRecordsPageSize": PREVIEW_LIMIT,
        }
    finally:
        connection.close()


def export_results(user_id: str, validation_id: str, state: str):
    _, connection = _owned_result(user_id, validation_id)
    headers = json.loads(connection.execute(
        "SELECT value FROM session_meta WHERE key = 'headers'"
    ).fetchone()[0])

    def generate():
        try:
            output = io.StringIO()
            writer = csv.writer(output)
            output.write("\ufeff")
            export_headers = (["RowNumber", "Errors"] if state != "valid" else []) + headers
            safe_headers = spreadsheet_safe_header(export_headers)
            writer.writerow([safe_headers[header] for header in export_headers])
            yield output.getvalue()
            if state == "duplicates":
                cursor = connection.execute(
                    "SELECT row_number, data, errors FROM records "
                    "WHERE errors LIKE '%Duplicate%' ORDER BY row_number"
                )
            else:
                cursor = connection.execute(
                    "SELECT row_number, data, errors FROM records WHERE is_valid = ? ORDER BY row_number",
                    (0 if state == "invalid" else 1,),
                )
            while True:
                rows = cursor.fetchmany(CHUNK_SIZE)
                if not rows:
                    break
                output.seek(0)
                output.truncate(0)
                for row_number, data, errors in rows:
                    record = json.loads(data)
                    values = [spreadsheet_safe_cell(record.get(header)) for header in headers]
                    prefix = [row_number, spreadsheet_safe_cell(errors)] if state != "valid" else []
                    writer.writerow(prefix + values)
                yield output.getvalue()
        finally:
            connection.close()

    return generate()


def get_export_filename(user_id: str, validation_id: str, state: str) -> str:
    _, connection = _owned_result(user_id, validation_id)
    try:
        row = connection.execute(
            "SELECT value FROM session_meta WHERE key = 'config'"
        ).fetchone()
        config = json.loads(row[0]) if row else {}
        object_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(config.get("targetObject") or "validation"))[:80]
        return f"{object_name}_{state}.csv"
    finally:
        connection.close()
