"""
Staged-file validation, built for 1M+ row files.

What changed compared with the previous version (and why):

  * Valid rows are STREAMED straight into the cleaned CSV while validating. They are no longer also stored as
    JSON in SQLite and then re-exported (that stored every row three times: upload + SQLite + cleaned CSV, and
    SQLite repeated every column name in every row -> ~2 GB for a 500 MB CSV).
  * SQLite now holds only the INVALID rows (as compact JSON arrays) plus tiny 64-bit hash tables.
  * CSV is read with pandas' C parser in big chunks (50k+ rows) instead of csv.reader + one dict per row.
  * Row-duplicate / unique-value checks use vectorised 64-bit hashes instead of a sha256 of a JSON dump per row.
  * Validation runs as a background JOB in a worker process: the HTTP request returns immediately, the browser
    polls a progress file (rows/s, ETA, running valid/invalid counts) and can cancel. No 2-hour HTTP request,
    and CPU-heavy pandas work no longer competes with the API's event loop.
  * Downloads: "valid" streams the cleaned CSV file, "invalid"/"duplicates" page through SQLite with a fresh
    connection per page. (The old export opened the SQLite connection in the request thread and read it from
    Starlette's worker threads -> sqlite3.ProgrammingError after the header row was sent -> the blank CSV.)
"""
import collections
import csv
import hashlib
import io
import itertools
import json
import logging
import multiprocessing
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterator, Optional

import numpy as np
import pandas as pd
from fastapi import HTTPException
from openpyxl import load_workbook

from app.services.validation_session_access import set_validation_session_owner
from app.services.validator_service import process_validation_batch
from app.utils.fast_records import df_to_records
from app.utils.csv_safety import (
    normalize_spreadsheet_headers,
    spreadsheet_safe_cell,
    spreadsheet_safe_header,
)


BASE_STAGING_DIR = os.path.join(os.getcwd(), "SureShift_staging_databases")
BASE_UPLOAD_DIR = os.path.join(BASE_STAGING_DIR, "migration_uploads")
BASE_RESULTS_DIR = os.path.join(BASE_STAGING_DIR, "validation_results")
PREVIEW_LIMIT = 50
EXPORT_PAGE_ROWS = 5000
MAX_UPLOAD_BYTES = int(os.getenv("SURESHIFT_MAX_MIGRATION_UPLOAD_BYTES", str(2 * 1024 * 1024 * 1024)))
UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024
CHUNK_CELLS = int(os.getenv("SURESHIFT_VALIDATION_CHUNK_CELLS", "2000000"))
MIN_CHUNK_ROWS, MAX_CHUNK_ROWS = 5_000, 100_000
VALIDATION_WORKERS = int(os.getenv("SURESHIFT_VALIDATION_WORKERS", str(max(1, min(2, os.cpu_count() or 1)))))
CHUNK_WORKERS = int(os.getenv("SURESHIFT_VALIDATION_PARALLEL", str(max(1, min(4, (os.cpu_count() or 1) - 1)))))
PROGRESS_INTERVAL_SECONDS = 0.5
_EMPTY_TOKENS = ["", "none", "<na>", "nat", "nan"]
logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------------------------------------------
# Upload staging (unchanged behaviour; 4 MB chunks and the blocking disk write moved off the event loop)
# ----------------------------------------------------------------------------------------------------------
def _user_key(user_id: str) -> str:
    return hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()


async def stage_validation_upload(
    user_id: str,
    file_name: str,
    read_chunk: Callable[[int], Awaitable[bytes]],
) -> str:
    from starlette.concurrency import run_in_threadpool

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
                await run_in_threadpool(target.write, chunk)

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


# ----------------------------------------------------------------------------------------------------------
# Reading: chunked DataFrames of strings (CSV via pandas C parser; XLSX via openpyxl read-only)
# ----------------------------------------------------------------------------------------------------------
def _is_empty_row(row) -> bool:
    return not any(value is not None and str(value).strip() for value in row)


def _blank_rows(df: pd.DataFrame) -> np.ndarray:
    """True for rows where every cell is empty/None. Vectorised: ~30 ms for 2M cells."""
    if df.empty:
        return np.zeros(0, dtype=bool)
    values = df.to_numpy(dtype=object)
    return ((values == "") | pd.isna(values)).all(axis=1)


def _chunk_rows_for(column_count: int) -> int:
    return max(MIN_CHUNK_ROWS, min(MAX_CHUNK_ROWS, CHUNK_CELLS // max(1, column_count)))


def _read_headers(path: str, extension: str, sheet_name: str) -> list[str]:
    if extension == ".csv":
        with open(path, "r", encoding="utf-8-sig", newline="") as source:
            raw_headers = next(csv.reader(source), None)
        if not raw_headers:
            raise HTTPException(status_code=400, detail="The CSV file is empty or has no header row.")
        return normalize_spreadsheet_headers(raw_headers)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            raise HTTPException(status_code=400, detail=f"Sheet '{sheet_name}' was not found.")
        return normalize_spreadsheet_headers(
            next(workbook[sheet_name].iter_rows(min_row=1, max_row=1, values_only=True), ())
        )
    finally:
        workbook.close()


def _estimate_rows(path: str, extension: str, sheet_name: str) -> Optional[int]:
    """Cheap row estimate for the progress bar (newline count for CSV; worksheet dimensions for XLSX)."""
    try:
        if extension == ".csv":
            newlines, last = 0, b"\n"
            with open(path, "rb") as source:
                while True:
                    block = source.read(8 * 1024 * 1024)
                    if not block:
                        break
                    newlines += block.count(b"\n")
                    last = block[-1:]
            return max(0, newlines - 1 + (0 if last == b"\n" else 1))
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            max_row = workbook[sheet_name].max_row
            return max(0, int(max_row) - 1) if max_row else None
        finally:
            workbook.close()
    except Exception:  # an estimate must never fail a validation
        return None


def _csv_chunks_pandas(path: str, headers: list[str], chunk_rows: int, usecols: Optional[list[str]]) -> Iterator[pd.DataFrame]:
    reader = pd.read_csv(
        path,
        encoding="utf-8-sig",
        dtype=str,
        keep_default_na=False,
        na_filter=False,
        header=0,
        names=headers,
        index_col=False,
        usecols=usecols,
        skip_blank_lines=False,   # keep blank lines so row numbers match the spreadsheet
        chunksize=chunk_rows,
        engine="c",
    )
    yield from reader


def _csv_chunks_fallback(path: str, headers: list[str], chunk_rows: int, usecols: Optional[list[str]], skip_records: int) -> Iterator[pd.DataFrame]:
    """Tolerant reader (rows with extra fields, odd quoting). Slower, only used when the C parser rejects the file."""
    wanted = [i for i, h in enumerate(headers) if usecols is None or h in usecols]
    names = [headers[i] for i in wanted]
    with open(path, "r", encoding="utf-8-sig", newline="") as source:
        rows = csv.reader(source)
        next(rows, None)
        batch = []
        for row in itertools.islice(rows, skip_records, None):
            batch.append([row[i] if i < len(row) else "" for i in wanted])
            if len(batch) >= chunk_rows:
                yield pd.DataFrame(batch, columns=names, dtype=object)
                batch = []
        if batch:
            yield pd.DataFrame(batch, columns=names, dtype=object)


def _iter_chunks(
    path: str,
    extension: str,
    sheet_name: str,
    headers: list[str],
    chunk_rows: int,
    usecols: Optional[list[str]] = None,
) -> Iterator[tuple[np.ndarray, pd.DataFrame]]:
    """Yields (spreadsheet row numbers, DataFrame) with fully-empty rows dropped but numbering preserved."""
    emitted = 0  # records handed out so far (blank ones included) -> lets the fallback resume mid-file

    def finish(df: pd.DataFrame):
        nonlocal emitted
        start = emitted
        emitted += len(df)
        numbers = np.arange(start + 2, start + 2 + len(df), dtype=np.int64)  # header is row 1
        blank = _blank_rows(df)
        if blank.any():
            df, numbers = df[~blank], numbers[~blank]
        return numbers, df.reset_index(drop=True)

    if extension == ".csv":
        try:
            for df in _csv_chunks_pandas(path, headers, chunk_rows, usecols):
                yield finish(df)
            return
        except (pd.errors.ParserError, ValueError) as exc:
            logger.warning("Fast CSV reader rejected the file (%s); resuming with the tolerant reader after %s rows.", exc, emitted)
        for df in _csv_chunks_fallback(path, headers, chunk_rows, usecols, emitted):
            yield finish(df)
        return

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = workbook[sheet_name].iter_rows(values_only=True)
        next(rows, None)
        wanted = [i for i, h in enumerate(headers) if usecols is None or h in usecols]
        names = [headers[i] for i in wanted]
        batch, blank = [], []
        for row in rows:
            batch.append([row[i] if i < len(row) else None for i in wanted])
            blank.append(_is_empty_row(row))
            if len(batch) >= chunk_rows:
                yield _finish_sheet(batch, blank, names, emitted)
                emitted += len(batch)
                batch, blank = [], []
        if batch:
            yield _finish_sheet(batch, blank, names, emitted)
    finally:
        workbook.close()


def _finish_sheet(batch, blank, names, emitted):
    df = pd.DataFrame(batch, columns=names, dtype=object)
    numbers = np.arange(emitted + 2, emitted + 2 + len(df), dtype=np.int64)
    keep = ~np.array(blank, dtype=bool)
    return numbers[keep], df[keep].reset_index(drop=True)


# ----------------------------------------------------------------------------------------------------------
# Hash helpers (vectorised 64-bit hashes stored as signed ints for SQLite)
# ----------------------------------------------------------------------------------------------------------
def _hash_rows(df: pd.DataFrame) -> np.ndarray:
    return pd.util.hash_pandas_object(df, index=False).to_numpy().view(np.int64)


def _normalise_for_unique(series: pd.Series) -> pd.Series:
    """Same normalisation the old code used: str -> strip -> lower; empty-ish values are ignored."""
    norm = series.astype(str).str.strip().str.lower()
    return norm.where(~norm.isin(_EMPTY_TOKENS))


def _hash_values(norm: pd.Series) -> np.ndarray:
    return pd.util.hash_array(norm.to_numpy(dtype=object)).view(np.int64)


def _existing_hashes(connection: sqlite3.Connection, table: str, hashes: list[int]) -> set[int]:
    found: set[int] = set()
    for start in range(0, len(hashes), 900):
        part = hashes[start:start + 900]
        placeholders = ",".join("?" * len(part))
        found.update(row[0] for row in connection.execute(f"SELECT h FROM {table} WHERE h IN ({placeholders})", part))
    return found


def _unique_mappings(mappings: list[dict], target_rules: dict, target_crm: str, dedupe_key: str) -> list[tuple[str, str]]:
    crm = (target_crm or "").lower()
    found = []
    for mapping in mappings:
        target_field = mapping.get("sfField") or mapping.get("targetField")
        source_field = mapping.get("csvField") or mapping.get("sourceField")
        rules = target_rules.get(target_field, {})
        is_unique = rules.get("unique", False)
        if crm == "salesforce":
            is_unique = is_unique or rules.get("externalId", False)
        elif crm in ("hubspot", "zendesk", "zoho"):
            is_unique = is_unique or target_field == dedupe_key
        if source_field and target_field and is_unique and not mapping.get("skipValidation"):
            found.append((source_field, target_field))
    return found


# ----------------------------------------------------------------------------------------------------------
# Per-chunk helpers
# ----------------------------------------------------------------------------------------------------------
_DUP_ROW_MESSAGE = "[Row: Duplicate Record found earlier in this file.]"


def _message_key(message: str) -> str:
    """'[Email: Duplicate value found across the file.]' -> '[Email: Duplicate' (what the validators also emit)."""
    cut = message.find("Duplicate")
    return message[: cut + len("Duplicate")] if cut != -1 else message


def _add_message(errors: dict[int, list[str]], row_number: int, message: str) -> None:
    errors.setdefault(row_number, []).append(message)


def _merge_chunk_result(result: dict, row_numbers: list[int], extra_errors: dict[int, list[str]]) -> tuple[list[dict], list[dict]]:
    """
    Returns (valid_records, invalid_items) after folding cross-chunk / whole-file problems into the validator's
    own result. Rows that were valid but hit a whole-file problem move to the invalid side. A message is not
    repeated when the validator already reported the same problem on that column.
    """
    invalid_items = list(result.get("invalidRecords", []))
    invalid_numbers = {int(item["rowNumber"]) for item in invalid_items if item.get("rowNumber") is not None}
    valid_numbers = [n for n in row_numbers if n not in invalid_numbers] if invalid_numbers else row_numbers
    valid_records = result.get("validRecords", [])

    if not extra_errors:
        return valid_records, invalid_items

    for item in invalid_items:
        extra = extra_errors.get(int(item.get("rowNumber") or 0))
        if extra:
            text = item.get("errors", "")
            for message in extra:
                if _message_key(message) not in text:
                    text = f"{text} {message}".strip()
            item["errors"] = text

    still_valid = []
    for number, record in zip(valid_numbers, valid_records):
        extra = extra_errors.get(number)
        if extra:
            invalid_items.append({"rowNumber": number, "originalRow": record, "errors": " ".join(extra)})
        else:
            still_valid.append(record)
    return still_valid, invalid_items


def _field_duplicate_messages(
    df: pd.DataFrame,
    row_numbers: np.ndarray,
    unique_maps: list[tuple[str, str]],
    duplicate_hashes: dict[str, np.ndarray],
    into: dict[int, list[str]],
) -> None:
    for source_field, target_field in unique_maps:
        dups = duplicate_hashes.get(target_field)
        if dups is None or not len(dups) or source_field not in df.columns:
            continue
        norm = _normalise_for_unique(df[source_field])
        present = norm.notna().to_numpy()
        if not present.any():
            continue
        hashes = np.zeros(len(df), dtype=np.int64)
        hashes[present] = _hash_values(norm[present])
        hit = present & np.isin(hashes, dups)
        text = f"[{source_field}: Duplicate value found across the file.]"
        for number in row_numbers[hit].tolist():
            _add_message(into, number, text)


def _records_with_numbers(df: pd.DataFrame, row_numbers: np.ndarray) -> list[dict]:
    records = df_to_records(df)
    for record, number in zip(records, row_numbers.tolist()):
        record["_originalRowNumber"] = number
    return records


def _invalid_insert_rows(items: list[dict], headers: list[str]) -> list[tuple]:
    rows = []
    for item in items:
        original = item.get("originalRow", {}) or {}
        rows.append((
            int(item.get("rowNumber") or 0),
            json.dumps([original.get(h) for h in headers], default=str, separators=(",", ":")),
            str(item.get("errors", "")),
        ))
    return rows


# ----------------------------------------------------------------------------------------------------------
# Result database helpers
# ----------------------------------------------------------------------------------------------------------
def _result_path(user_id: str, validation_id: str) -> str:
    if not isinstance(validation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", validation_id):
        raise HTTPException(status_code=400, detail="Invalid validation reference.")
    return os.path.join(BASE_RESULTS_DIR, _user_key(user_id), f"{validation_id}.db")


def _connect(path: str) -> sqlite3.Connection:
    # Every operation opens its own short-lived connection, so a connection never crosses threads.
    # (check_same_thread=False is a belt-and-braces guard for FastAPI's thread pool.)
    connection = sqlite3.connect(path, timeout=60, check_same_thread=False)
    return connection


def _owned_result(user_id: str, validation_id: str) -> tuple[str, sqlite3.Connection]:
    path = _result_path(user_id, validation_id)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Validation results were not found or have expired.")
    os.utime(path, None)
    connection = _connect(path)
    owner = connection.execute("SELECT value FROM session_meta WHERE key = 'owner_user_id'").fetchone()
    if not owner or owner[0] != str(user_id):
        connection.close()
        raise HTTPException(status_code=404, detail="Validation results were not found or have expired.")
    return path, connection


def _load_meta(connection: sqlite3.Connection) -> dict:
    meta = {}
    for key, value in connection.execute("SELECT key, value FROM session_meta"):
        try:
            meta[key] = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            meta[key] = value
    return meta


def _read_stats(connection: sqlite3.Connection, total: int) -> dict:
    invalid = connection.execute("SELECT COUNT(*) FROM invalid").fetchone()[0]
    duplicates = connection.execute("SELECT COUNT(*) FROM invalid WHERE errors LIKE '%Duplicate%'").fetchone()[0]
    return {"total": total, "valid": max(0, total - invalid), "invalid": invalid, "duplicates": duplicates}


def _page_invalid_records(connection: sqlite3.Connection, headers: list[str], offset: int, limit: int) -> list[dict]:
    rows = connection.execute(
        "SELECT row_number, data, errors FROM invalid ORDER BY row_number LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return [
        {"rowNumber": number, "originalRow": dict(zip(headers, json.loads(data))), "errors": errors}
        for number, data, errors in rows
    ]


def _clean_paths(user_id: str, clean_file_id: str) -> tuple[str, str]:
    upload_dir = os.path.join(BASE_UPLOAD_DIR, _user_key(user_id))
    return os.path.join(upload_dir, f"{clean_file_id}.csv"), os.path.join(upload_dir, f"{clean_file_id}.json")


# ----------------------------------------------------------------------------------------------------------
# Parallel chunk validation (worker side). Mappings / rules are sent ONCE per worker, not once per chunk.
# ----------------------------------------------------------------------------------------------------------
_WORKER_CONFIG: tuple = ()


def _init_chunk_worker(mappings, dedupe_key, target_rules, target_crm) -> None:
    global _WORKER_CONFIG
    _WORKER_CONFIG = (mappings, dedupe_key, target_rules, target_crm)


def _validate_chunk_in_worker(records: list) -> dict:
    mappings, dedupe_key, target_rules, target_crm = _WORKER_CONFIG
    return process_validation_batch(records, mappings, dedupe_key, target_rules, "", target_crm)


# ----------------------------------------------------------------------------------------------------------
# The validation run (executes inside a worker process, or inline for the legacy synchronous endpoint)
# ----------------------------------------------------------------------------------------------------------
class _Cancelled(Exception):
    pass


class _Reporter:
    """Writes progress to a small JSON file that the status endpoint reads; also watches for a cancel flag."""

    def __init__(self, progress_path: Optional[str], cancel_path: Optional[str]):
        self.progress_path = progress_path
        self.cancel_path = cancel_path
        self.started = time.time()
        self._last_write = 0.0
        self.state: dict = {"state": "running", "phase": "starting", "percent": 0}

    def update(self, force: bool = False, **fields) -> None:
        self.state.update(fields)
        now = time.time()
        if not self.progress_path or (not force and now - self._last_write < PROGRESS_INTERVAL_SECONDS):
            return
        self._last_write = now
        self.state["updatedAt"] = now
        self.state["elapsedSeconds"] = round(now - self.started, 1)
        temporary = f"{self.progress_path}.{os.getpid()}.tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as output:
                json.dump(self.state, output, default=str)
            os.replace(temporary, self.progress_path)
        except OSError:  # Windows can briefly lock the file while it is being read; the next tick retries
            pass

    def check_cancel(self) -> None:
        if self.cancel_path and os.path.exists(self.cancel_path):
            raise _Cancelled()


def _run_validation(user_id: str, file_id: str, config: dict, validation_id: str, reporter: _Reporter) -> dict:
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

    headers = _read_headers(path, extension, sheet_name)
    chunk_rows = _chunk_rows_for(len(headers))
    unique_maps = _unique_mappings(mappings, target_rules, target_crm, dedupe_key)
    clean_file_id = uuid.uuid4().hex
    clean_path, clean_meta_path = _clean_paths(user_id, clean_file_id)
    os.makedirs(os.path.dirname(clean_path), exist_ok=True)
    result_dir = os.path.join(BASE_RESULTS_DIR, _user_key(user_id))
    os.makedirs(result_dir, exist_ok=True)
    db_path = os.path.join(result_dir, f"{validation_id}.db")
    scratch_path = os.path.join(result_dir, f"{validation_id}.scratch.db")
    temporary_clean = f"{clean_path}.tmp"

    reporter.update(force=True, phase="counting", phaseLabel="Reading file size", percent=1)
    total_estimate = _estimate_rows(path, extension, sheet_name)
    reporter.update(force=True, rowsTotal=total_estimate)

    connection = _connect(db_path)
    scratch = _connect(scratch_path)
    clean_output = None
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("CREATE TABLE session_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE invalid (row_number INTEGER PRIMARY KEY, data TEXT NOT NULL, errors TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE uniq_counts (fld TEXT NOT NULL, h INTEGER NOT NULL, cnt INTEGER NOT NULL, "
            "PRIMARY KEY (fld, h)) WITHOUT ROWID"
        )
        set_validation_session_owner(connection, user_id)

        scratch.execute("PRAGMA journal_mode = OFF")
        scratch.execute("PRAGMA synchronous = OFF")
        scratch.execute("CREATE TABLE seen_rows (h INTEGER PRIMARY KEY) WITHOUT ROWID")

        # ---- Pass 1 (only when a field must be unique): count every value in the whole file --------------
        duplicate_hashes: dict[str, np.ndarray] = {}
        scan_share = 0.0
        if unique_maps:
            scan_share = 0.2
            columns = sorted({source for source, _ in unique_maps if source in headers})
            scanned, scan_started = 0, time.time()
            reporter.update(force=True, phase="scanning", phaseLabel="Checking unique fields across the whole file")
            for _, df in _iter_chunks(path, extension, sheet_name, headers, chunk_rows, usecols=columns):
                reporter.check_cancel()
                for source_field, target_field in unique_maps:
                    if source_field not in df.columns:
                        continue
                    norm = _normalise_for_unique(df[source_field]).dropna()
                    if norm.empty:
                        continue
                    values, counts = np.unique(_hash_values(norm), return_counts=True)
                    connection.executemany(
                        "INSERT INTO uniq_counts (fld, h, cnt) VALUES (?, ?, ?) "
                        "ON CONFLICT (fld, h) DO UPDATE SET cnt = cnt + excluded.cnt",
                        zip(itertools.repeat(target_field), values.tolist(), counts.tolist()),
                    )
                scanned += len(df)
                share = min(1.0, scanned / total_estimate) if total_estimate else 0.5
                reporter.update(percent=round(1 + share * scan_share * 100), rowsProcessed=scanned)
            connection.commit()
            for _, target_field in unique_maps:
                rows = connection.execute("SELECT h FROM uniq_counts WHERE fld = ? AND cnt > 1", (target_field,)).fetchall()
                duplicate_hashes[target_field] = np.array(sorted({r[0] for r in rows}), dtype=np.int64)

        # ---- Pass 2: validate chunk by chunk, streaming valid rows to the cleaned CSV --------------------
        clean_output = open(temporary_clean, "w", encoding="utf-8-sig", newline="")
        clean_writer = csv.writer(clean_output)
        clean_writer.writerow(headers)

        counters = {"total": 0, "valid": 0, "invalid": 0}
        valid_preview: list[dict] = []
        phase_started = time.time()
        reporter.update(force=True, phase="validating", phaseLabel="Validating rows", rowsProcessed=0)

        # Optional parallelism: chunks are validated by a small pool of processes, results are consumed IN ORDER
        # by this process, which owns the SQLite / CSV writers. 1 worker (or 1 CPU) = validate inline.
        pool = None
        if CHUNK_WORKERS > 1:
            pool = ProcessPoolExecutor(
                max_workers=CHUNK_WORKERS,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_init_chunk_worker,
                initargs=(mappings, dedupe_key, target_rules, target_crm),
            )
        pending: collections.deque = collections.deque()

        def consume_one() -> None:
            numbers, extra_errors, rows_in_chunk, outcome = pending.popleft()
            result = outcome.result() if pool else outcome
            valid_records, invalid_items = _merge_chunk_result(result, numbers, extra_errors)
            if valid_records:
                clean_writer.writerows([[record.get(h) for h in headers] for record in valid_records])
                if len(valid_preview) < PREVIEW_LIMIT:
                    valid_preview.extend(valid_records[: PREVIEW_LIMIT - len(valid_preview)])
            if invalid_items:
                connection.executemany(
                    "INSERT INTO invalid (row_number, data, errors) VALUES (?, ?, ?)",
                    _invalid_insert_rows(invalid_items, headers),
                )
                connection.commit()
            counters["total"] += rows_in_chunk
            counters["valid"] += len(valid_records)
            counters["invalid"] += len(invalid_items)

            done = counters["total"]
            rate = done / max(time.time() - phase_started, 0.001)
            share = min(1.0, done / total_estimate) if total_estimate else None
            reporter.update(
                percent=round(1 + (scan_share + (1 - scan_share) * share) * 97) if share is not None else None,
                rowsProcessed=done,
                rowsTotal=max(total_estimate or 0, done),
                validCount=counters["valid"],
                invalidCount=counters["invalid"],
                rowsPerSecond=round(rate),
                etaSeconds=round((total_estimate - done) / rate) if total_estimate and rate and done < total_estimate else 0,
            )
            if done // 100_000 != (done - rows_in_chunk) // 100_000:
                logger.info("Validation %s: %s rows processed", validation_id, f"{done:,}")

        try:
            for row_numbers, df in _iter_chunks(path, extension, sheet_name, headers, chunk_rows):
                reporter.check_cancel()
                if df.empty:
                    continue
                extra_errors: dict[int, list[str]] = {}

                # exact duplicate of a row in an EARLIER chunk (same-chunk duplicates are caught by the validator)
                hashes = _hash_rows(df)
                unique_hashes = np.unique(hashes).tolist()
                for number in row_numbers[np.isin(hashes, list(_existing_hashes(scratch, "seen_rows", unique_hashes)))].tolist():
                    _add_message(extra_errors, number, _DUP_ROW_MESSAGE)
                scratch.executemany("INSERT OR IGNORE INTO seen_rows (h) VALUES (?)", ((h,) for h in unique_hashes))

                # unique / external-id values repeated anywhere in the file
                _field_duplicate_messages(df, row_numbers, unique_maps, duplicate_hashes, extra_errors)

                records = _records_with_numbers(df, row_numbers)
                if pool:
                    outcome = pool.submit(_validate_chunk_in_worker, records)
                else:
                    outcome = process_validation_batch(records, mappings, dedupe_key, target_rules, "", target_crm)
                pending.append((row_numbers.tolist(), extra_errors, len(df), outcome))
                while len(pending) > (CHUNK_WORKERS if pool else 0):
                    consume_one()
            while pending:
                consume_one()
        finally:
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
        total, valid_count, invalid_count = counters["total"], counters["valid"], counters["invalid"]

        reporter.update(force=True, phase="finalizing", phaseLabel="Finishing up", percent=99)
        clean_output.close()
        clean_output = None
        os.replace(temporary_clean, clean_path)
        with open(clean_meta_path, "w", encoding="utf-8") as output:
            json.dump({
                "extension": ".csv",
                "originalName": f"Cleaned_{os.path.basename(metadata.get('originalName', 'upload.csv'))}",
                "sizeBytes": os.path.getsize(clean_path),
                "createdAt": datetime.now(timezone.utc).timestamp(),
            }, output)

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
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        logger.info("Validation %s complete: %s", validation_id, stats)
        return {
            "validationId": validation_id,
            "cleanFileId": clean_file_id,
            "fileName": meta["fileName"],
            "stats": stats,
            "validRecords": valid_preview,
            "invalidRecords": _page_invalid_records(connection, headers, 0, PREVIEW_LIMIT),
            "invalidRecordsPageSize": PREVIEW_LIMIT,
        }
    except BaseException:
        if clean_output is not None:
            clean_output.close()
        connection.close()
        for candidate in (
            db_path, f"{db_path}-wal", f"{db_path}-shm", temporary_clean, clean_path, clean_meta_path,
        ):
            if os.path.exists(candidate):
                try:
                    os.remove(candidate)
                except OSError:
                    pass
        raise
    finally:
        for handle in (connection, scratch):
            try:
                handle.close()
            except sqlite3.Error:
                pass
        for candidate in (scratch_path, f"{scratch_path}-wal", f"{scratch_path}-shm"):
            if os.path.exists(candidate):
                try:
                    os.remove(candidate)
                except OSError:
                    pass


def validate_staged_file(user_id: str, file_id: str, config: dict) -> dict:
    """Synchronous entry point (legacy endpoints): same engine, no progress reporting."""
    return _run_validation(user_id, file_id, config, uuid.uuid4().hex, _Reporter(None, None))


# ----------------------------------------------------------------------------------------------------------
# Background jobs: start / status / cancel
# ----------------------------------------------------------------------------------------------------------
_executor: Optional[ProcessPoolExecutor] = None
_executor_lock = threading.Lock()
_futures: dict[str, object] = {}


def _get_executor() -> ProcessPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ProcessPoolExecutor(
                max_workers=VALIDATION_WORKERS,
                mp_context=multiprocessing.get_context("spawn"),
            )
        return _executor


def _reset_executor() -> None:
    global _executor
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None


def _job_paths(user_id: str, validation_id: str) -> tuple[str, str]:
    base = os.path.join(BASE_RESULTS_DIR, _user_key(user_id), validation_id)
    return f"{base}.progress.json", f"{base}.cancel"


def _error_detail(exc: BaseException):
    if isinstance(exc, HTTPException):
        return exc.detail
    if isinstance(exc, (OSError, ValueError, json.JSONDecodeError)):
        return f"Could not validate the uploaded file: {exc}"
    return f"Validation failed unexpectedly: {exc}"


def run_validation_job(user_id: str, file_id: str, config: dict, validation_id: str) -> None:
    """Worker-process entry point. Never raises: the outcome is written to the progress file."""
    progress_path, cancel_path = _job_paths(user_id, validation_id)
    reporter = _Reporter(progress_path, cancel_path)
    try:
        result = _run_validation(user_id, file_id, config, validation_id, reporter)
        reporter.update(force=True, state="done", phase="done", phaseLabel="Done", percent=100, result=result)
    except _Cancelled:
        reporter.update(force=True, state="cancelled", phase="cancelled", phaseLabel="Cancelled")
    except BaseException as exc:  # noqa: BLE001 - report everything to the user
        logger.exception("Validation job %s failed", validation_id)
        reporter.update(force=True, state="error", phase="error", error=_error_detail(exc))
    finally:
        if os.path.exists(cancel_path):
            try:
                os.remove(cancel_path)
            except OSError:
                pass


def start_validation_job(user_id: str, file_id: str, config: dict) -> dict:
    _uploaded_file(user_id, file_id)  # fail fast on a bad / expired file id
    validation_id = uuid.uuid4().hex
    progress_path, _ = _job_paths(user_id, validation_id)
    os.makedirs(os.path.dirname(progress_path), exist_ok=True)
    with open(progress_path, "w", encoding="utf-8") as output:
        json.dump({"state": "queued", "phase": "queued", "phaseLabel": "Waiting for a free worker", "percent": 0,
                   "updatedAt": time.time()}, output)
    try:
        _futures[validation_id] = _get_executor().submit(run_validation_job, user_id, file_id, config, validation_id)
    except BrokenProcessPool:
        _reset_executor()
        _futures[validation_id] = _get_executor().submit(run_validation_job, user_id, file_id, config, validation_id)
    return {"jobId": validation_id, "validationId": validation_id}


def _read_progress(path: str) -> Optional[dict]:
    for _ in range(3):
        try:
            with open(path, "r", encoding="utf-8") as source:
                return json.load(source)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            time.sleep(0.05)
    return None


def get_validation_job(user_id: str, validation_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", validation_id or ""):
        raise HTTPException(status_code=400, detail="Invalid validation reference.")
    progress_path, _ = _job_paths(user_id, validation_id)
    state = _read_progress(progress_path)
    if state is None:
        raise HTTPException(status_code=404, detail="Validation job was not found or has expired.")

    future = _futures.get(validation_id)
    if state.get("state") in ("queued", "running"):
        crashed = future is not None and future.done() and future.exception() is not None
        orphaned = future is None and time.time() - float(state.get("updatedAt", 0)) > 90  # server restarted mid-job
        if crashed or orphaned:
            state = {"state": "error", "phase": "error",
                     "error": "The validation worker stopped unexpectedly (server restart or out of memory). "
                              "Please run the validation again."}
            if crashed:
                _reset_executor()
    elif future is not None and future.done():
        _futures.pop(validation_id, None)

    progress = {k: v for k, v in state.items() if k not in ("result", "error", "state")}
    response = {"jobId": validation_id, "state": state.get("state"), "progress": progress}
    if state.get("state") == "done":
        response["result"] = state.get("result")
    if state.get("state") == "error":
        response["error"] = state.get("error")
    return response


def cancel_validation_job(user_id: str, validation_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", validation_id or ""):
        raise HTTPException(status_code=400, detail="Invalid validation reference.")
    progress_path, cancel_path = _job_paths(user_id, validation_id)
    if not os.path.exists(progress_path):
        raise HTTPException(status_code=404, detail="Validation job was not found or has expired.")
    with open(cancel_path, "w", encoding="utf-8") as flag:
        flag.write("1")
    return {"jobId": validation_id, "cancelRequested": True}


# ----------------------------------------------------------------------------------------------------------
# Browsing / editing / exporting results
# ----------------------------------------------------------------------------------------------------------
def get_invalid_page(user_id: str, validation_id: str, offset: int, limit: int) -> dict:
    _, connection = _owned_result(user_id, validation_id)
    try:
        headers = _load_meta(connection).get("headers", [])
        total = connection.execute("SELECT COUNT(*) FROM invalid").fetchone()[0]
        return {"total": total, "records": _page_invalid_records(connection, headers, offset, limit)}
    finally:
        connection.close()


def revalidate_records(user_id: str, validation_id: str, records: list[dict]) -> dict:
    """
    Re-check edited rows. Rows that are now valid are appended to the cleaned CSV and leave the `invalid` table;
    rows that are still invalid stay (with fresh errors). Nothing is rewritten, so this takes milliseconds
    regardless of how big the file is.
    """
    _, connection = _owned_result(user_id, validation_id)
    try:
        if not all(isinstance(record, dict) for record in records):
            raise HTTPException(status_code=400, detail="Edited validation records must be objects.")
        meta = _load_meta(connection)
        headers, config = meta["headers"], meta.get("config") or {}
        mappings = config.get("mappings") or []
        target_rules = config.get("sfRules") or {}
        target_crm = config.get("targetCrmId", "salesforce")
        dedupe_key = config.get("dedupeKey", "")
        row_numbers = [int(record.get("_originalRowNumber", record.get("rowNumber", 0))) for record in records]
        unique_maps = _unique_mappings(mappings, target_rules, target_crm, dedupe_key)

        # whole-file unique check: take this row's OLD values out of the counts, then look the NEW ones up
        extra_errors: dict[int, list[str]] = {}
        if unique_maps:
            old_rows = {}
            for start in range(0, len(row_numbers), 500):
                part = row_numbers[start:start + 500]
                for number, data in connection.execute(
                    f"SELECT row_number, data FROM invalid WHERE row_number IN ({','.join('?' * len(part))})", part
                ):
                    old_rows[number] = dict(zip(headers, json.loads(data)))
            old_df = pd.DataFrame(list(old_rows.values()), dtype=object) if old_rows else pd.DataFrame()
            new_df = pd.DataFrame([{h: record.get(h) for h in headers} for record in records], dtype=object)
            for source_field, target_field in unique_maps:
                if source_field in old_df.columns:
                    norm = _normalise_for_unique(old_df[source_field]).dropna()
                    for value in _hash_values(norm).tolist() if len(norm) else []:
                        connection.execute(
                            "UPDATE uniq_counts SET cnt = cnt - 1 WHERE fld = ? AND h = ? AND cnt > 0", (target_field, value)
                        )
                if source_field not in new_df.columns:
                    continue
                norm = _normalise_for_unique(new_df[source_field])
                for index, number in enumerate(row_numbers):
                    if pd.isna(norm.iloc[index]):
                        continue
                    value = int(pd.util.hash_array(np.array([norm.iloc[index]], dtype=object)).view(np.int64)[0])
                    found = connection.execute(
                        "SELECT cnt FROM uniq_counts WHERE fld = ? AND h = ?", (target_field, value)
                    ).fetchone()
                    if found and found[0] > 0:
                        _add_message(extra_errors, number, f"[{source_field}: Duplicate value found across the file.]")
                    connection.execute(
                        "INSERT INTO uniq_counts (fld, h, cnt) VALUES (?, ?, 1) "
                        "ON CONFLICT (fld, h) DO UPDATE SET cnt = cnt + 1", (target_field, value)
                    )

        chunk_result = process_validation_batch(records, mappings, dedupe_key, target_rules, "", target_crm)
        valid_records, invalid_items = _merge_chunk_result(chunk_result, row_numbers, extra_errors)

        connection.executemany("DELETE FROM invalid WHERE row_number = ?", [(n,) for n in row_numbers])
        if invalid_items:
            connection.executemany(
                "INSERT OR REPLACE INTO invalid (row_number, data, errors) VALUES (?, ?, ?)",
                _invalid_insert_rows(invalid_items, headers),
            )
        connection.commit()

        if valid_records:
            clean_path, _ = _clean_paths(user_id, meta["cleanFileId"])
            with open(clean_path, "a", encoding="utf-8-sig", newline="") as output:
                csv.writer(output).writerows([[record.get(h) for h in headers] for record in valid_records])

        stats = _read_stats(connection, int(meta["stats"]["total"]))
        connection.execute("INSERT OR REPLACE INTO session_meta (key, value) VALUES ('stats', ?)", (json.dumps(stats),))
        connection.commit()
        return {
            "stats": stats,
            "invalidRecords": _page_invalid_records(connection, headers, 0, PREVIEW_LIMIT),
            "invalidRecordsPageSize": PREVIEW_LIMIT,
        }
    finally:
        connection.close()


def _csv_text(rows: list[list]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer).writerows(rows)
    return buffer.getvalue()


def export_results(user_id: str, validation_id: str, state: str):
    """
    Returns a generator of CSV text. It touches NO shared database connection:
      valid       -> streams the cleaned CSV that was written during validation
      invalid/dup -> pages through SQLite using a brand-new connection per page (keyset pagination)
    so it is safe to be iterated from Starlette's worker threads.
    """
    path, connection = _owned_result(user_id, validation_id)
    try:
        meta = _load_meta(connection)
    finally:
        connection.close()
    headers = meta.get("headers", [])
    clean_path, _ = _clean_paths(user_id, meta.get("cleanFileId", ""))

    export_headers = ([ "RowNumber", "Errors"] if state != "valid" else []) + headers
    safe_headers = spreadsheet_safe_header(export_headers)
    header_line = "\ufeff" + _csv_text([[safe_headers[h] for h in export_headers]])

    if state == "valid":
        if not os.path.isfile(clean_path):
            raise HTTPException(status_code=404, detail="The cleaned file is no longer available. Re-run the validation.")

        def stream_valid():
            yield header_line
            with open(clean_path, "r", encoding="utf-8-sig", newline="") as source:
                reader = csv.reader(source)
                next(reader, None)
                while True:
                    batch = list(itertools.islice(reader, EXPORT_PAGE_ROWS))
                    if not batch:
                        break
                    yield _csv_text([[spreadsheet_safe_cell(cell) for cell in row] for row in batch])

        return stream_valid()

    where = "WHERE errors LIKE '%Duplicate%' AND row_number > ?" if state == "duplicates" else "WHERE row_number > ?"

    def stream_invalid():
        yield header_line
        last = 0
        while True:
            page_connection = _connect(path)
            try:
                rows = page_connection.execute(
                    f"SELECT row_number, data, errors FROM invalid {where} ORDER BY row_number LIMIT ?",
                    (last, EXPORT_PAGE_ROWS),
                ).fetchall()
            finally:
                page_connection.close()
            if not rows:
                break
            last = rows[-1][0]
            yield _csv_text([
                [number, spreadsheet_safe_cell(errors)] + [spreadsheet_safe_cell(cell) for cell in json.loads(data)]
                for number, data, errors in rows
            ])

    return stream_invalid()


def get_export_filename(user_id: str, validation_id: str, state: str) -> str:
    _, connection = _owned_result(user_id, validation_id)
    try:
        row = connection.execute("SELECT value FROM session_meta WHERE key = 'config'").fetchone()
        config = json.loads(row[0]) if row else {}
        object_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(config.get("targetObject") or "validation"))[:80]
        return f"{object_name}_{state}.csv"
    finally:
        connection.close()
