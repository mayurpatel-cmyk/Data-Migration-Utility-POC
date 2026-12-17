import asyncio
import inspect
import hashlib
import httpx
import traceback
import logging
import time
import zipfile
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException, Depends, File, UploadFile
from app.api.dependencies.auth import get_current_user, get_user_from_token
from app.services.validator_service import process_validation_batch
from app.utils.config import supabase
from app.services.crm_service import CrmService, is_crm_session_expired, crm_session_expired
from app.services.crm_query_service import CrmQueryService
import math
import csv
from fpdf import FPDF
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from app.services.migrators.salesforce_migrator import SalesforceMigrator
from app.services.migrators.zoho_migrator import ZohoMigrator
from app.services.migrators.zendesk_migrator import ZendeskMigrator
from app.services.migrators.hubspot_migrator import HubspotMigrator
from app.services.migrators.salesforce_file_migrator import SalesforceFileMigrator
from app.services.file_migration_estimator import FileMigrationEstimator
from app.services.payload_builder import PayloadBuilderService
from app.services.audit_service import AuditService
from app.services.field_access_utils import find_non_writable_mapped_fields
from app.services.id_mapping_service import IdMappingService
from app.services.parent_scope_service import ParentScopeService, ParentScopeError, ScopeContext
from app.services.migrators.cross_crm_file_migrator import CrossCrmFileMigrator
from app.services.crm_picklist_sync_service import MultiCrmPicklistSyncService
from app.services.file_adapters.registry import supported_crms, effective_strategy
from app.services.picklist_sync_service import PicklistSyncError, PicklistSyncService
from app.services.migrators.salesforce_file_migrator import FileMigrationCheckpoint
from app.services.resilience.retry import RetryingClient, ApiQuotaExhausted, CircuitOpen
from app.services.store import RunStore, RunNotFound, RunForbidden
from app.services.run_access import RunAccess
from app.services.org_identity import org_aliases, org_key
from app.services import run_recovery
from app.services.resumable_runner import (
    ResumableRunner, PassSpec, RunInterrupted, DiskSpaceLow, CheckpointWriteFailed,
)
from app.utils.web_security import ACCESS_COOKIE_NAME, is_allowed_origin

import uuid
import sqlite3
import urllib.parse
import os
import io
import json
import csv
from datetime import datetime
from fastapi.responses import StreamingResponse

import re

from app.services.staging_cleanup_service import cleanup_stale_staging_databases, DEFAULT_MAX_AGE_HOURS
from app.services.validation_session_access import (
    set_validation_session_owner,
    validation_session_is_owned,
)
from app.utils.csv_safety import normalize_spreadsheet_headers, spreadsheet_safe_header, spreadsheet_safe_row

logger = logging.getLogger(__name__)

router = APIRouter()
BASE_STAGING_DIR = os.path.join(os.getcwd(), "SureShift_staging_databases")
BASE_MIGRATION_UPLOAD_DIR = os.path.join(BASE_STAGING_DIR, "migration_uploads")
MAX_MIGRATION_UPLOAD_BYTES = int(os.getenv("SURESHIFT_MAX_MIGRATION_UPLOAD_BYTES", str(2 * 1024 * 1024 * 1024)))
MIGRATION_UPLOAD_CHUNK_BYTES = 1024 * 1024

MIGRATORS = {
    "salesforce": SalesforceMigrator(),
    "zoho": ZohoMigrator(),
    "zendesk": ZendeskMigrator(),
    "hubspot": HubspotMigrator()
}

# Files/Attachments migration works for any CRM pair that has a file adapter registered
FILE_MIGRATION_CRMS = supported_crms()
FILE_MIGRATOR = CrossCrmFileMigrator()
FILE_MIGRATION_ESTIMATOR = FileMigrationEstimator()
FILE_MIGRATION_DEFAULT_SAFETY_THRESHOLD = 0.90

_SESSION_ID_RE = re.compile(r'^[A-Za-z0-9_-]+$')

def _require_valid_session_id(session_id: str) -> str:
    if not session_id or not _SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid session ID.")
    return session_id


def _migration_upload_dir(user_id: str) -> str:
    user_key = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()
    return os.path.join(BASE_MIGRATION_UPLOAD_DIR, user_key)


def _migration_upload_paths(user_id: str, upload_id: str) -> tuple[str, str]:
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id or ""):
        raise HTTPException(status_code=400, detail="Invalid uploaded file reference.")
    upload_dir = _migration_upload_dir(user_id)
    meta_path = os.path.join(upload_dir, f"{upload_id}.json")
    if not os.path.isfile(meta_path):
        raise HTTPException(status_code=404, detail="Uploaded file was not found or has expired.")
    try:
        with open(meta_path, "r", encoding="utf-8") as meta_file:
            metadata = json.load(meta_file)
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=410, detail="Uploaded file metadata is unavailable.")
    extension = metadata.get("extension")
    if extension not in (".csv", ".xlsx"):
        raise HTTPException(status_code=410, detail="Uploaded file format is unavailable.")
    file_path = os.path.join(upload_dir, f"{upload_id}{extension}")
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Uploaded file was not found or has expired.")
    os.utime(meta_path, None)
    os.utime(file_path, None)
    return file_path, extension


def _inspect_migration_file(file_path: str, extension: str) -> dict:
    headers_map = {}
    sample_rows = {}
    row_counts = {}

    def is_empty_row(row):
        return not any(value is not None and str(value).strip() for value in row)

    if extension == ".csv":
        with open(file_path, "r", encoding="utf-8-sig", newline="") as source:
            rows = csv.reader(source)
            raw_headers = next(rows, None)
            if not raw_headers:
                raise HTTPException(status_code=400, detail="The CSV file is empty or has no header row.")
            headers = normalize_spreadsheet_headers(raw_headers)
            samples = []
            for row in rows:
                if is_empty_row(row):
                    continue
                if len(samples) < 5:
                    samples.append({header: row[index] if index < len(row) else None for index, header in enumerate(headers)})
                if len(samples) == 5:
                    break
            headers_map["Sheet1"] = headers
            sample_rows["Sheet1"] = samples
            row_counts["Sheet1"] = None
        sheets = ["Sheet1"]
    else:
        workbook = load_workbook(file_path, read_only=True, data_only=True)
        try:
            sheets = workbook.sheetnames
            for sheet_name in sheets:
                worksheet = workbook[sheet_name]
                rows = worksheet.iter_rows(values_only=True)
                raw_headers = next(rows, ())
                headers = normalize_spreadsheet_headers(raw_headers)
                samples = []
                for row in rows:
                    if is_empty_row(row):
                        continue
                    if len(samples) < 5:
                        samples.append({header: row[index] if index < len(row) else None for index, header in enumerate(headers)})
                    if len(samples) == 5:
                        break
                headers_map[sheet_name] = headers
                sample_rows[sheet_name] = samples
                row_counts[sheet_name] = None
        finally:
            workbook.close()
    return {
        "sheets": sheets,
        "headersMap": headers_map,
        "sampleRows": sample_rows,
        "rowCounts": row_counts,
    }


def _read_migration_file_rows(file_path: str, extension: str, sheet_name: str) -> list:
    """Read the selected staged sheet on the server; the browser never sends row JSON."""
    records = []

    def append_row(headers, row):
        if not any(value is not None and str(value).strip() for value in row):
            return
        records.append({
            header: row[index] if index < len(row) else None
            for index, header in enumerate(headers)
        })

    if extension == ".csv":
        with open(file_path, "r", encoding="utf-8-sig", newline="") as source:
            rows = csv.reader(source)
            headers = next(rows, None)
            if not headers:
                raise ValueError("The CSV file is empty or has no header row.")
            headers = normalize_spreadsheet_headers(headers)
            for row in rows:
                append_row(headers, row)
        return records

    workbook = load_workbook(file_path, read_only=True, data_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            raise ValueError(f"Sheet '{sheet_name}' was not found in the uploaded workbook.")
        rows = workbook[sheet_name].iter_rows(values_only=True)
        raw_headers = next(rows, ())
        headers = normalize_spreadsheet_headers(raw_headers)
        for row in rows:
            append_row(headers, row)
    finally:
        workbook.close()
    return records


@router.post("/api/migration/upload")
async def upload_migration_file(file: UploadFile = File(...), current_user=Depends(get_current_user)):
    extension = os.path.splitext(file.filename or "")[1].lower()
    if extension not in (".csv", ".xlsx"):
        raise HTTPException(status_code=400, detail="Upload a UTF-8 CSV or .xlsx file. Legacy .xls files are not supported.")

    upload_id = uuid.uuid4().hex
    upload_dir = _migration_upload_dir(current_user.id)
    os.makedirs(upload_dir, exist_ok=True)
    file_path = os.path.join(upload_dir, f"{upload_id}{extension}")
    metadata_path = os.path.join(upload_dir, f"{upload_id}.json")
    size_bytes = 0

    try:
        with open(file_path, "wb") as target:
            while True:
                chunk = await file.read(MIGRATION_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                size_bytes += len(chunk)
                if size_bytes > MAX_MIGRATION_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds the {MAX_MIGRATION_UPLOAD_BYTES // (1024 * 1024)} MB upload limit.",
                    )
                target.write(chunk)

        inspected = _inspect_migration_file(file_path, extension)
        metadata = {
            "extension": extension,
            "originalName": os.path.basename(file.filename or f"upload{extension}"),
            "sizeBytes": size_bytes,
            "createdAt": time.time(),
        }
        with open(metadata_path, "w", encoding="utf-8") as meta_file:
            json.dump(metadata, meta_file)
        return {"fileId": upload_id, **metadata, **inspected}
    except HTTPException:
        for path in (file_path, metadata_path):
            if os.path.exists(path):
                os.remove(path)
        raise
    except (UnicodeDecodeError, OSError, ValueError, csv.Error, zipfile.BadZipFile, InvalidFileException) as exc:
        for path in (file_path, metadata_path):
            if os.path.exists(path):
                os.remove(path)
        raise HTTPException(status_code=400, detail=f"Could not read the uploaded file: {exc}")

# ==========================================
# CRM SESSION EXPIRY (shared by both websockets)
# ==========================================
def _note_stop(store, code: str, message: str) -> None:
    """Remember WHY a run stopped so the recovery panel can explain it to whoever opens it next."""
    try:
        if store is not None:
            store.set_stop_reason(code, str(message)[:400])
    except Exception:
        logger.exception("Could not record stop reason")


def _supersede_parent(user_id, store) -> None:
    """A 'start over' run replaces its parent: stop the parent from being resumed in parallel."""
    parent_id = store._run_row()["parent_run_id"]
    if not parent_id:
        return
    try:
        parent = RunAccess.open(user_id, parent_id)
        try:
            if parent.status() != "completed":
                parent.set_status("superseded")
        finally:
            parent.close()
    except Exception:
        logger.exception("Could not mark parent run %s as superseded", parent_id)


def _session_expired_payload(sides, failed_status: str, log: str = None) -> dict:
    """The frontend (isSocketAuthExpired) redirects to the Source/Target connection page on this."""
    return {
        "log": log or "Your CRM session has expired. Please log in again.",
        "status": "SessionExpired",
        "authExpired": True,
        "sessionExpired": True,
        "errorCode": "SESSION_EXPIRED",
        "expiredSides": list(sides),
        "failedStatus": failed_status,
    }


async def _resolve_live_credentials(websocket, user_id, pairs, failed_status: str):
    """
    pairs = [("source", "salesforce"), ("target", "zoho")]. Returns {side: creds} with live tokens,
    or None after telling the client which side(s) must log in again (socket is closed).
    """
    creds, expired_sides = {}, []
    for side, crm in pairs:
        try:
            creds[side] = await CrmService.ensure_valid_credentials(user_id, crm, side)
        except HTTPException as e:
            if is_crm_session_expired(e):
                expired_sides.append(side)
            else:
                raise
    if expired_sides:
        await websocket.send_json(_session_expired_payload(expired_sides, failed_status))
        await websocket.close()
        return None
    return creds


def _defer_foreign_references(mappings: list, source_crm: str) -> list:
    """Reference values coming from another CRM (Zendesk / Zoho / HubSpot) are that CRM's ids, not Salesforce Ids.
    They are swapped for the new Ids by the id map when the job runs, so validation must not format-check them.
    CSV and Salesforce sources keep the strict check (their values are expected to be real Salesforce Ids)."""
    if (source_crm or "").lower() in ("salesforce", "csv", ""):
        return mappings
    return [dict(m, deferReferenceCheck=True) if m.get("type") == "reference" else m for m in mappings]


def get_db_path(session_id: str):
    session_id = _require_valid_session_id(session_id)
    crm_folder, obj_folder = _parse_session_id(session_id)
    target_dir = os.path.join(BASE_STAGING_DIR, crm_folder, obj_folder)
    os.makedirs(target_dir, exist_ok=True)
    return os.path.join(target_dir, f"{session_id}.db")

def _parse_session_id(session_id: str):
    """session_id is minted as f"{source_crm}_{safe_obj}_{timestamp}_{uuid}"
    (see the validation route below). Re-validation requests only carry the
    session_id, not the original source_crm/object name, so this recovers
    them from the id itself -- the same convention get_db_path already
    relies on for its staging folder layout."""
    parts = session_id.split('_')
    crm = parts[0] if len(parts) > 0 else "uncategorized"
    obj = parts[1] if len(parts) > 1 else "unknown_object"
    return crm, obj


def _iter_session_rows(db_path: str, is_valid: bool):
    """Streams parsed record dicts for one validity bucket from a staging DB
    without loading the whole set into memory. Opens its own connection so it
    can be re-invoked for multi-pass exports."""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("SELECT data FROM records WHERE is_valid = ?", (1 if is_valid else 0,))
        while True:
            batch = cur.fetchmany(1000)
            if not batch:
                break
            for (data,) in batch:
                yield json.loads(data)
    finally:
        conn.close()


async def _run_blocking_with_heartbeat(websocket, fn, waiting_log: str, interval: float = 8.0, **kwargs):
    """Runs a blocking function (network uploads, PDF generation) in a worker thread so the event loop -- and with it
    the websocket ping/pong and every other request -- keeps running, and sends a progress line every `interval`
    seconds so the browser / proxy never sees a silent socket during a slow upload."""
    task = asyncio.create_task(asyncio.to_thread(fn, **kwargs))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=interval)
            if done:
                return task.result()
            try:
                await websocket.send_json({"log": waiting_log, "status": "Finalizing"})
            except Exception:
                pass  # client went away; keep the worker running so the report still gets saved / queued
    except asyncio.CancelledError:
        # Don't abandon the worker: let it finish saving (or queueing) the report in the background.
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        raise


def _persist_validation_history(*, user_id, session_id, source_crm, target_crm, target_object,
                                stats, db_path, auth_token, user_email=None, user_name=None):
    """Saves the validation_history row + valid/invalid CSVs from the staging DB.
    Never raises into the websocket flow, but failures are logged at ERROR with
    the session id so they are not invisible. Optional arguments (user_email,
    user_name) are only passed if AuditService's signature accepts them."""
    try:
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT id, data, errors FROM records WHERE is_valid = 0").fetchall()
        finally:
            conn.close()
        invalid_records = [{"originalRow": dict(json.loads(r[1]), _db_id=r[0]), "errors": r[2]} for r in rows]

        kwargs = dict(
            user_id=user_id,
            session_id=session_id,
            source_crm=source_crm,
            target_crm=target_crm,
            target_object=target_object,
            stats=stats,
            invalid_records=invalid_records,
            auth_token=auth_token,
            valid_records_factory=lambda: _iter_session_rows(db_path, True),
        )
        accepted = inspect.signature(AuditService.generate_and_save_validation_report).parameters
        for name, value in (("user_email", user_email), ("user_name", user_name)):
            if name in accepted:
                kwargs[name] = value

        AuditService.generate_and_save_validation_report(**kwargs)
        return True
    except Exception:
        logger.exception("[VALIDATION HISTORY] Failed to persist history for session %s", session_id)
        return False


def chunk_dataset(data: list, chunk_size: int = 5000):
    for i in range(0, len(data), chunk_size):
        yield data[i:i + chunk_size]

def sort_jobs_by_dependency(jobs):
    sorted_jobs, pass3_jobs = [], []
    visited, visiting = set(), set()

    def visit(job):
        target_obj = job.get("targetObject")
        if target_obj in visited: return
        visiting.add(target_obj)

        dependencies = []
        for m in job.get("mappings", []):
            if m.get("type") == "reference" and m.get("referenceTo"):
                dependencies.extend(m.get("referenceTo"))

        defer_references_to = []
        for dep in dependencies:
            parent_job = next((j for j in jobs if j.get("targetObject") == dep), None)
            if parent_job:
                if dep in visiting:
                    defer_references_to.append(dep)
                else:
                    visit(parent_job)

        visiting.remove(target_obj)
        visited.add(target_obj)

        job["deferReferencesTo"] = defer_references_to
        sorted_jobs.append(job)

        if defer_references_to:
            pass3_patch = dict(job)
            pass3_patch["isPass3Patch"] = True
            pass3_patch["onlyReferencesTo"] = defer_references_to
            pass3_jobs.append(pass3_patch)

    for job in jobs: visit(job)
    return sorted_jobs + pass3_jobs


# ==========================================
# FILE/ATTACHMENT MIGRATION API-BUDGET GATE
# ==========================================
async def resolve_file_migration_scope(
    websocket: WebSocket, client, source_creds, target_creds, user_id: str,
    job_id_map: dict, target_object: str, job_index: int,
    migrate_attachments: bool, migrate_files: bool, send_log,
    source_crm: str = "salesforce", target_crm: str = "salesforce", source_object: str = "",
) -> dict:
    """
    Runs the pre-flight API budget estimate for this job's file/attachment pass and,
    if it doesn't fit the current daily allocation on either org, pauses the websocket
    and waits for the client to acknowledge a decision before any download/upload call
    is made. Returns the (possibly reduced) job_id_map to actually migrate, or an
    empty dict if the user chose to skip.
    """
    await send_log(f"[{target_object}] Calculating file migration API budget...")

    try:
        estimate = await FILE_MIGRATION_ESTIMATOR.estimate(
            client, source_creds, target_creds, user_id, list(job_id_map.keys()),
            migrate_attachments, migrate_files, send_log,
            safety_threshold=FILE_MIGRATION_DEFAULT_SAFETY_THRESHOLD,
            source_crm=source_crm, target_crm=target_crm, source_object=source_object,
            strategy=effective_strategy(source_crm, target_crm, "bulk_zip"),
        )
    except Exception as e:
        await send_log(
            f"[{target_object}] Could not calculate API budget ({str(e)}) -- "
            f"proceeding without a pre-flight estimate."
        )
        return job_id_map

    if estimate.fits_in_budget:
        await send_log(
            f"[{target_object}] Budget check passed: ~{estimate.estimated_total_calls:,} API calls "
            f"needed for {estimate.total_file_count:,} file(s), well within today's allocation."
        )
        return job_id_map

    job_ref = f"{target_object}#{job_index}"
    await websocket.send_json({
        "status": "AwaitingFileMigrationApproval",
        "log": f"[{target_object}] {estimate.message}",
        "fileMigrationBudget": {
            "jobRef": job_ref,
            "targetObject": target_object,
            "message": estimate.message,
            "bindingOrg": estimate.binding_org,
            "estimatedDownloadCalls": estimate.estimated_download_calls,
            "estimatedUploadCalls": estimate.estimated_upload_calls,
            "estimatedTotalCalls": estimate.estimated_total_calls,
            "totalRecordCount": estimate.total_record_count,
            "safeRecordCount": estimate.safe_record_count,
            "totalFileCount": estimate.total_file_count,
            "safeFileCount": estimate.safe_file_count,
            "sourceAvailable": estimate.source_budget.available_calls,
            "targetAvailable": estimate.target_budget.available_calls,
        },
    })

    decision_msg = await websocket.receive_json()
    decision = (decision_msg.get("fileMigrationDecision") or {})
    action = decision.get("action")
    matched_ref = decision.get("jobRef")

    if matched_ref and matched_ref != job_ref:
        await send_log(
            f"[{target_object}] File migration decision did not match the pending job "
            f"(expected '{job_ref}', got '{matched_ref}') -- skipping this pass for safety."
        )
        return {}

    if action == "proceed_limited":
        included_ids, excluded_ids = FILE_MIGRATION_ESTIMATOR.select_batch_within_budget(
            list(job_id_map.keys()), estimate.safe_record_count
        )
        await send_log(
            f"[{target_object}] Proceeding with {len(included_ids):,} of {len(job_id_map):,} record(s) "
            f"({len(excluded_ids):,} deferred to a future run once the daily allocation resets)."
        )
        return {oid: job_id_map[oid] for oid in included_ids}

    elif action == "proceed_full":
        await send_log(
            f"[{target_object}] Proceeding with the FULL scope despite exceeding the estimated safe "
            f"budget, per explicit user override. This may hit Salesforce's daily API limit mid-run."
        )
        return job_id_map

    else:
        await send_log(f"[{target_object}] File migration skipped for this pass by user decision.")
        return {}


# ==========================================
# CORE MIGRATION ROUTE (checkpointed / resumable)
# ==========================================
class _SafeSocket:
    """
    A vanished client flips `gone` instead of raising in the middle of a CRM call. The runner checks
    `gone` at segment boundaries, so every interruption lands on a clean checkpoint.
    """

    def __init__(self, ws: WebSocket):
        self._ws = ws
        self.gone = False

    async def send_json(self, data):
        if self.gone:
            return
        try:
            await self._ws.send_json(data)
        except Exception:
            self.gone = True

    async def receive_json(self):
        try:
            return await self._ws.receive_json()
        except Exception:
            self.gone = True
            raise WebSocketDisconnect()

    async def close(self):
        try:
            await self._ws.close()
        except Exception:
            pass


def _ui_safe(value):
    if isinstance(value, float) and math.isnan(value):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value) if value is not None else ""


def _format_results_for_ui(success, errors, skipped):
    safe_success = [{k: _ui_safe(v) for k, v in rec.items()} for rec in success]

    formatted_errors = []
    for err in errors:
        if not isinstance(err, dict):
            err = {"Raw_Data": str(err), "Target_Error": "Unknown error format."}
        formatted_errors.append({
            "record": {k: _ui_safe(v) for k, v in err.items() if k != "Target_Error"},
            "error": err.get("Target_Error", "API rejected this record."),
        })

    formatted_skipped = []
    for rec in skipped:
        if not isinstance(rec, dict):
            rec = {"Raw_Data": str(rec), "Target_SkipReason": "Unknown skip reason."}
        formatted_skipped.append({
            "record": {k: _ui_safe(v) for k, v in rec.items() if k != "Target_SkipReason"},
            "reason": rec.get("Target_SkipReason", "Skipped: no matching record found."),
        })
    return safe_success, formatted_errors, formatted_skipped


@router.websocket("/ws/migrate")
async def websocket_migration(ws: WebSocket):
    """
    mode = "start" (default) | "resume" | "retry_failed"
      start        payload: {queue|job fields}                -> new run, replies {runId} first
      resume       payload: {runId, mode:"resume"}            -> continues an interrupted run
      retry_failed payload: {runId, mode:"retry_failed"}      -> child run of a completed run, failed rows only
      restart      payload: {runId, mode:"restart", acknowledgeDuplicates?} -> fresh run, same configuration
    The run may belong to a colleague connected to the same org(s); RunAccess authorizes by org identity.
    """
    if not is_allowed_origin(ws.headers.get("origin")):
        await ws.close(code=1008)
        return
    await ws.accept()
    websocket = _SafeSocket(ws)
    auth_token = ws.cookies.get(ACCESS_COOKIE_NAME)
    store = None
    heartbeat_task = None
    lock_owner = uuid.uuid4().hex
    final_status = "interrupted"
    lock_held = False
    retry_baseline_success = 0
    retry_attempted = 0

    try:
        await websocket.send_json({"log": "System: Multi-Object Engine Initialized.", "status": "Initializing..."})
        payload = await websocket.receive_json()

        mode = str(payload.get("mode") or "start").lower()
        if mode not in ("start", "resume", "retry_failed", "restart"):
            await websocket.send_json({"log": f"FATAL: Unknown mode '{mode}'.", "status": "Failed"})
            await websocket.close()
            return

        raw_queue = payload.get("queue") or [payload]
        try:
            user = get_user_from_token(auth_token) if auth_token else None
        except HTTPException:
            user = None
        if not user:
            await websocket.send_json({"log": "FATAL: Invalid or expired session.", "status": "Failed"})
            await websocket.close()
            return

        user_id = user.id
        user_email = getattr(user, "email", None)
        user_name = (getattr(user, "user_metadata", None) or {}).get("full_name")

        # ---------------- run lifecycle ----------------
        if mode == "start":
            execution_queue = sort_jobs_by_dependency(raw_queue)
            store = RunStore.create(user_id, payload, execution_queue)
        else:
            try:
                parent = RunAccess.open(user_id, str(payload.get("runId") or ""))
            except (RunNotFound, RunForbidden, ValueError):
                await websocket.send_json({"log": "FATAL: Run not found.", "status": "Failed"})
                await websocket.close()
                return

            if mode == "resume":
                if parent.status() in ("completed", "failed", "superseded"):
                    await websocket.send_json({"log": f"FATAL: A {parent.status()} run cannot be resumed.", "status": "Failed"})
                    parent.close()
                    await websocket.close()
                    return
                store = parent
            elif mode == "restart":
                try:
                    store = parent.fork_for_restart(acknowledge_duplicates=bool(payload.get("acknowledgeDuplicates")))
                except ValueError as e:
                    await websocket.send_json({"log": f"FATAL: {e}", "status": "Failed"})
                    parent.close()
                    await websocket.close()
                    return
                finally:
                    parent.close()
            else:
                try:
                    if parent.status() != "completed":
                        raise ValueError("Only a completed run can be retried; resume interrupted runs instead.")
                    store = parent.fork_for_retry(only_pending=bool(payload.get("onlyQueued")))
                except ValueError as e:
                    await websocket.send_json({"log": f"FATAL: {e}", "status": "Failed"})
                    parent.close()
                    await websocket.close()
                    return
                finally:
                    parent.close()
            execution_queue = store.load_queue()

        if not store.acquire_lock(lock_owner):
            await websocket.send_json({"log": "FATAL: This run is still locked by a previous session (after a crash it frees itself within ~30 seconds). Wait a moment and try again.", "status": "Failed"})
            await websocket.close()
            return
        lock_held = True

        async def _heartbeat():
            while True:
                await asyncio.sleep(10)
                store.heartbeat(lock_owner)

        heartbeat_task = asyncio.create_task(_heartbeat())
        await websocket.send_json({
            "log": f"System: Run {store.run_id} ({mode}).", "status": "Running", "runId": store.run_id, "mode": mode,
        })

        source_crm = execution_queue[0].get("sourceCrmId", "zendesk").lower()
        target_crm = execution_queue[0].get("targetCrmId", "salesforce").lower()

        pairs = ([("source", source_crm)] if source_crm != "csv" else []) + [("target", target_crm)]
        live = await _resolve_live_credentials(websocket, user_id, pairs, "Failed")
        if live is None:
            return  # client was told to log in again; the run stays resumable

        source_creds = live.get("source")
        source_migrator = MIGRATORS.get(source_crm) if source_crm != "csv" else None
        target_creds = live["target"]
        target_migrator = MIGRATORS.get(target_crm)
        if target_migrator is None or not callable(getattr(target_migrator, "upload", None)):
            # e.g. Zendesk: it can be a SOURCE (extract) but has no write adapter yet. Fail clearly instead of
            # letting every row fail one by one.
            final_status = "failed"
            await websocket.send_json({
                "log": f"FATAL: Writing data into {target_crm.capitalize()} is not supported yet "
                       f"(it can only be used as a migration source).",
                "status": "Failed",
            })
            await websocket.close()
            return

        async def send_log(msg: str, status: str = "Running"):
            await websocket.send_json({"log": msg, "status": status})

        async def send_progress(progress: dict):
            await websocket.send_json({"progress": progress})

        def should_stop() -> bool:
            return websocket.gone or store.get_kv("cancel") == "1"

        source_instance = (source_creds or {}).get("instance_url") or (source_creds or {}).get("api_domain") or (source_creds or {}).get("subdomain")
        target_instance = target_creds.get("instance_url") or target_creds.get("api_domain") or target_creds.get("subdomain")

        # ---------------- never continue a run against a DIFFERENT org ----------------
        run_meta = store.run_meta()
        if mode in ("resume", "retry_failed", "restart"):
            mismatch = await asyncio.to_thread(
                run_recovery.org_mismatch, run_meta, source_crm, source_creds, target_crm, target_creds
            )
            if mismatch:
                if mode == "resume":
                    _note_stop(store, "org_mismatch", mismatch)  # lock is released and status restored in `finally`
                else:
                    store.abandon()  # discard the child run created for this refused request
                    store, lock_held = None, False
                await websocket.send_json({"log": f"FATAL: {mismatch}", "status": "Failed", "errorCode": "ORG_MISMATCH"})
                await websocket.close()
                return
        if mode == "resume":
            store.delete_kv("cancel")         # a cancelled run may be resumed from its checkpoint
            store.clear_stop_reason()
            if payload.get("includeFailed"):
                store.requeue_failed()        # resume AND re-send the rows that failed
        if mode == "restart":
            _supersede_parent(user_id, store)

        # ---------------- org identity, ownership, hand-over ----------------
        if mode in ("start", "restart") or not (run_meta.get("targetOrg") or run_meta.get("targetOrgAliases")):
            _src_aliases = await asyncio.to_thread(org_aliases, source_crm, source_creds) if source_creds else []
            _tgt_aliases = await asyncio.to_thread(org_aliases, target_crm, target_creds)
            store.set_run_meta(
                startedBy={"id": str(user_id), "name": user_name or user_email, "email": user_email},
                sourceCrm=source_crm, targetCrm=target_crm,
                sourceOrg=_src_aliases[0] if _src_aliases else None,
                targetOrg=_tgt_aliases[0] if _tgt_aliases else None,
                sourceOrgAliases=_src_aliases,
                targetOrgAliases=_tgt_aliases,
                jobTargets=[q.get("targetObject") for q in execution_queue],
                keyedJobs=[i for i, q in enumerate(execution_queue) if q.get("correlationField")],
            )
        store.add_participant(user_id, user_name or user_email, mode)
        if mode == "start":
            store.set_run_meta(runKind="migration", retryRound=0, resumeCount=0)
        elif mode == "restart":
            store.set_run_meta(runKind="restart", retryRound=0, resumeCount=0)
        elif mode == "retry_failed":
            store.set_run_meta(runKind="retry")  # the round number was set when the retry run was created
        elif mode == "resume":
            store.set_run_meta(resumeCount=int(run_meta.get("resumeCount") or 0) + 1)
        if mode == "retry_failed":
            _c = store.counts()
            retry_baseline_success = _c.get("success", 0)
            retry_attempted = _c.get("pending", 0)

        if store.user_id != str(user_id) and mode in ("resume", "retry_failed"):
            for j, q in enumerate(execution_queue):
                pairs = [
                    ((r.get("Id") or r.get("id")), r.get("Target_Id"))
                    for r in store.job_success_records(j)
                    if (r.get("Id") or r.get("id")) and r.get("Target_Id")
                ]
                if pairs:
                    IdMappingService.save_mappings(
                        user_id, source_crm, target_crm, q.get("targetObject"), pairs,
                        source_instance=source_instance, target_instance=target_instance,
                    )

        async with RetryingClient(httpx.AsyncClient(timeout=120.0)) as client:
            runner = ResumableRunner(store, client, send_log, should_stop, send_progress)

            for job_index, job in enumerate(execution_queue):
                target_object = job.get("targetObject")
                source_object = job.get("sourceObject", "")
                extraction_query = job.get("extractionQuery", "").strip()
                mappings = [m for m in job.get("mappings", []) if m.get("targetField") or m.get("sfField")]
                op_mode = job.get("operationMode", "insert")
                batch_size = int(job.get("batchSize", 5000))
                ext_id_field = job.get("externalIdField") or job.get("targetExtIdField", "")
                time_filter = job.get("migrationTimeFilter")
                migrate_attachments = job.get("migrateAttachments", False)
                migrate_files = job.get("migrateFiles", False)

                if not mappings:
                    continue
                if store.is_job_done(job_index):
                    await websocket.send_json({
                        "jobCompleted": {"jobIndex": job_index, "targetObject": target_object}
                    })
                    continue
                if should_stop():
                    raise RunInterrupted()

                if migrate_attachments or migrate_files:
                    await send_log(
                        f"[{target_object}] File/attachment migration requested "
                        f"(Attachments={migrate_attachments}, Files={migrate_files}, "
                        f"source={source_crm}, target={target_crm})."
                    )

                sf_rules = job.get("sfRules", {})
                fls_violations = find_non_writable_mapped_fields(mappings, sf_rules, op_mode)
                if fls_violations:
                    final_status = "failed"
                    await websocket.send_json({
                        "log": f"[{target_object}] FATAL: {len(fls_violations)} mapped field(s) can't be "
                               f"written by the connected {target_crm.capitalize()} user "
                               f"({', '.join(v['label'] for v in fls_violations)}). Remove them from the "
                               f"mapping (or connect a user with field-level write access) and re-validate "
                               f"before running.",
                        "status": "Failed",
                        "fieldAccessErrors": fls_violations,
                    })
                    await websocket.close()
                    return

                # ---------------- picklist sync (only for fields whose Sync toggle is ON; also on retry / resume) ----------------
                if source_crm != "csv" and not job.get("isPass3Patch", False):
                    picklist_sync_mappings = [m for m in mappings if m.get("syncPicklistValues")]
                    if picklist_sync_mappings:
                        picklist_sync_started = time.perf_counter()
                        if source_crm == "salesforce" and target_crm == "salesforce":
                            sync_result = await PicklistSyncService.sync(
                                client, source_creds, target_creds, user_id,
                                source_object, target_object, picklist_sync_mappings, send_log,
                            )
                        else:   # Zendesk / Zoho / HubSpot on either side
                            sync_result = await MultiCrmPicklistSyncService.sync(
                                client, source_crm, target_crm, source_creds, target_creds, user_id,
                                source_object, target_object, picklist_sync_mappings, send_log,
                            )
                        if target_crm == "salesforce":
                            await send_log(
                                f"[{target_object}] Timing: Picklist sync took "
                                f"{time.perf_counter() - picklist_sync_started:.2f}s."
                            )
                        if sync_result["failed"]:
                            final_status = "failed"
                            await websocket.send_json({
                                "log": f"[{target_object}] FATAL: picklist sync failed for "
                                       f"{', '.join(sync_result['failed'])}. Aborting before data load.",
                                "status": "Failed",
                            })
                            await websocket.close()
                            return

                # ---------------- extract once, then freeze ----------------
                source_prep_started = time.perf_counter()
                if store.is_extracted(job_index):
                    source_records = store.load_extracted(job_index)
                    if mode == "retry_failed":
                        _pending = len(store.pending_row_idxs(job_index))
                        await send_log(
                            f"[{target_object}] Retry: re-sending {_pending} failed/corrected record(s); "
                            f"{max(len(source_records) - _pending, 0)} already migrated record(s) are kept."
                        )
                    else:
                        await send_log(f"[{target_object}] Using {len(source_records)} frozen source record(s) from the checkpoint.")
                    if store.take_refresh_flag(job_index):
                        # Retry / edit: parents may have been created since this job was frozen. Re-link references.
                        async def _remap(rows, _m=mappings):
                            await IdMappingService.remap_reference_fields(
                                rows, _m, user_id, source_crm, target_crm,
                                source_instance=source_instance, target_instance=target_instance, send_log=send_log,
                            )
                        try:
                            relinked = await run_recovery.refresh_references(store, job_index, mappings, source_records, _remap)
                            if relinked:
                                await send_log(f"[{target_object}] Re-linked references on {relinked} re-queued record(s) using Ids created since the first attempt.")
                        except Exception as exc:
                            logger.exception("Reference refresh failed for run %s job %s", store.run_id, job_index)
                            await send_log(f"[{target_object}] WARNING: could not refresh reference links ({exc}); sending the saved values.")
                else:
                    source_records, actual_query_used = [], None
                    session_id = job.get("sessionId")
                    if source_crm == "csv":
                        upload_id = job.get("sourceFileId")
                        if upload_id:
                            try:
                                upload_path, upload_extension = _migration_upload_paths(user_id, str(upload_id))
                                await send_log(f"[{target_object}] Reading the staged file on the server...")
                                source_records = await _run_blocking_with_heartbeat(
                                    websocket,
                                    _read_migration_file_rows,
                                    f"[{target_object}] Still reading the staged file...",
                                    interval=5.0,
                                    file_path=upload_path,
                                    extension=upload_extension,
                                    sheet_name=str(job.get("sheetName") or "Sheet1"),
                                )
                            except (HTTPException, OSError, ValueError) as exc:
                                final_status = "failed"
                                detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                                await websocket.send_json({
                                    "log": f"[{target_object}] FATAL: Could not read the staged upload: {detail}",
                                    "status": "Failed",
                                })
                                await websocket.close()
                                return
                            source_mode = "Staged CSV/XLSX Upload"
                            await send_log(f"[{target_object}] Loaded {len(source_records):,} records from the staged file.")
                        else:
                            source_records = store.get_csv_rows(job_index)
                            expected_count = int(job.get("expectedRecordCount") or 0)
                            if expected_count and len(source_records) < expected_count:
                                final_status = "failed"
                                await websocket.send_json({
                                    "log": (
                                        f"[{target_object}] FATAL: the browser sent only {len(source_records):,} of "
                                        f"{expected_count:,} validated records. The job is missing the cleaned file "
                                        f"reference (sourceFileId); refusing to migrate a partial set."
                                    ),
                                    "status": "Failed",
                                })
                                await websocket.close()
                                return
                            source_mode = "CSV Upload"
                            await send_log(f"[{target_object}] Loaded {len(source_records):,} records from CSV payload.")
                    elif session_id:
                        db_path = get_db_path(session_id)
                        if not validation_session_is_owned(db_path, user_id):
                            final_status = "failed"
                            await send_log(f"[{target_object}] FATAL: Validation session not found or not owned by this user.", "Failed")
                            await websocket.close()
                            return
                        conn = sqlite3.connect(db_path)
                        cursor = conn.cursor()
                        cursor.execute("SELECT data FROM records WHERE is_valid = 1")
                        source_records = [json.loads(row[0]) for row in cursor.fetchall()]
                        try:
                            cursor.execute("SELECT value FROM session_meta WHERE key = 'query_used'")
                            meta_row = cursor.fetchone()
                            if meta_row:
                                actual_query_used = meta_row[0]
                        except sqlite3.OperationalError:
                            pass
                        conn.close()
                        source_mode = "Staged (Pre-Validated) Records"
                        await send_log(f"[{target_object}] Loaded {len(source_records)} valid records from staging.")
                    else:
                        source_mode = "Direct API Sync"
                        await send_log(f"[{target_object}] Direct API extraction from {source_crm.capitalize()}...")
                        try:
                            extract_result = await ParentScopeService.extract(
                                source_migrator, client, source_creds, source_object, extraction_query, mappings,
                                send_log, time_filter,
                                ScopeContext(user_id, source_crm, target_crm, source_instance, target_instance),
                            )
                        except ParentScopeError as exc:
                            final_status = "failed"
                            await websocket.send_json({"log": f"[{target_object}] FATAL: {exc}", "status": "Failed"})
                            await websocket.close()
                            return
                        if isinstance(extract_result, tuple):
                            source_records, actual_query_used = extract_result
                        else:
                            source_records = extract_result

                    ref_raw = run_recovery.capture_reference_raw(source_records, mappings)  # BEFORE the remap
                    await IdMappingService.remap_reference_fields(
                        source_records, mappings, user_id, source_crm, target_crm,
                        source_instance=source_instance, target_instance=target_instance, send_log=send_log,
                    )
                    store.set_job_meta(job_index, sessionId=session_id, sourceMode=source_mode, actualQueryUsed=actual_query_used)
                    store.save_extracted(job_index, source_records)  # the freeze point: resume never re-extracts
                    store.save_ref_raw(job_index, ref_raw)          # lets a retry re-link children to parents created later
                if target_crm == "salesforce":
                    await send_log(
                        f"[{target_object}] Timing: Source load/extract, reference remap, and checkpoint "
                        f"took {time.perf_counter() - source_prep_started:.2f}s."
                    )

                if source_crm == "csv" and op_mode != "delete" and not job.get("isPass3Patch", False):
                    if mappings:
                        csv_sync_mappings = [
                            m for m in mappings
                            if not (target_crm == "zendesk" and m.get("syncPicklistValues") is False)
                        ]
                        csv_sync = await MultiCrmPicklistSyncService.sync_from_rows(
                            client, target_crm, target_creds, user_id, target_object,
                            csv_sync_mappings, source_records, send_log, auto=True,
                        )
                        if csv_sync["failed"]:
                            final_status = "failed"
                            await websocket.send_json({
                                "log": f"[{target_object}] FATAL: picklist sync failed for "
                                       f"{', '.join(csv_sync['failed'])}. Aborting before data load.",
                                "status": "Failed",
                            })
                            await websocket.close()
                            return

                # ---------------- plan passes ----------------
                options_base = {
                    "targetObject": target_object, "targetExtIdField": ext_id_field, "operationMode": op_mode,
                    "token": target_creds.get("access_token"), "instance_url": target_instance,
                    "batchSize": batch_size, "userId": user_id,
                }
                has_self_ref = any(
                    m.get("type") == "reference" and target_object in (m.get("referenceTo") or []) for m in mappings
                )
                base_opts = {"targetObject": target_object, "targetExtIdField": ext_id_field}
                defer = job.get("deferReferencesTo", [])

                if job.get("isPass3Patch", False):
                    plan = [(3, "Pass 3 (Patch)", "upsert", {**base_opts, "onlyReferencesTo": job.get("onlyReferencesTo", []), "operationMode": "upsert"})]
                elif op_mode == "delete":
                    plan = [(1, "Deletion", "delete", {"targetObject": target_object, "operationMode": "delete"})]
                elif has_self_ref:
                    plan = [
                        (1, "Pass 1", op_mode, {**base_opts, "excludeReferencesTo": defer, "skipSelfReferencing": True, "operationMode": op_mode}),
                        (2, "Pass 2", "upsert", {**base_opts, "onlySelfReferencing": True, "operationMode": "upsert"}),
                    ]
                else:
                    plan = [(1, "Standard Sync", op_mode, {**base_opts, "excludeReferencesTo": defer, "operationMode": op_mode})]

                parent_job_idx = None
                if job.get("isPass3Patch", False):
                    parent_job_idx = next(
                        (i for i, q in enumerate(execution_queue) if q.get("targetObject") == target_object and not q.get("isPass3Patch")),
                        None,
                    )

                segment_size = batch_size if target_crm == "salesforce" else min(batch_size, 100)
                segment_size = max(1, segment_size)

                guarded_picklists: dict = {}
                if target_crm == "salesforce" and op_mode != "delete":
                    try:
                        picklist_guard_started = time.perf_counter()
                        guarded_picklists = await PicklistSyncService.load_active_picklist_values(
                            client, target_creds, user_id, target_object, mappings,
                        )
                        await send_log(
                            f"[{target_object}] Timing: Target picklist guard load took "
                            f"{time.perf_counter() - picklist_guard_started:.2f}s."
                        )
                    except (PicklistSyncError, httpx.HTTPError) as exc:
                        final_status = "failed"
                        await websocket.send_json({
                            "log": f"[{target_object}] FATAL: could not read target picklist values ({exc}). "
                                   f"Aborting before data load to avoid creating inactive picklist values.",
                            "status": "Failed",
                        })
                        await websocket.close()
                        return

                for pass_no, pass_name, pass_op, builder_opts in plan:
                    coerce_errors: list = []  # rows rejected by the payload builder (bad type / missing match key)
                    payload_build_started = time.perf_counter()
                    payload_data = PayloadBuilderService.build_payload(
                        source_records, mappings, {**builder_opts, "nullStrings": job.get("nullStrings")}, target_crm,
                        errors=coerce_errors,
                    )
                    if target_crm == "salesforce":
                        await send_log(
                            f"[{target_object}] Timing: Built {len(payload_data):,} payload records from "
                            f"{len(source_records):,} source records in "
                            f"{time.perf_counter() - payload_build_started:.2f}s."
                        )
                    if guarded_picklists:
                        _settled = store.settled_row_idxs(job_index, pass_no)
                        _locked = [i for i in payload_data if i["originalIndex"] in _settled]
                        _open = [i for i in payload_data if i["originalIndex"] not in _settled]
                        _open, rejected = PicklistSyncService.reject_unknown_values(_open, guarded_picklists)
                        payload_data = sorted(_locked + _open, key=lambda i: i["originalIndex"])
                        if rejected:
                            coerce_errors.extend({"originalIndex": r["originalIndex"], "message": r["message"]} for r in rejected)
                            counts: dict = {}
                            for r in rejected:
                                for fld, val in r["bad"]:
                                    counts.setdefault(fld, {}).setdefault(val, 0)
                                    counts[fld][val] += 1
                            for fld, vals in counts.items():
                                sample = ", ".join(f"{v!r} x{n}" for v, n in list(vals.items())[:5])
                                more = f" (+{len(vals) - 5} more)" if len(vals) > 5 else ""
                                await send_log(
                                    f"[{target_object}] Picklist '{fld}': values not in the target picklist "
                                    f"(Sync Picklist is OFF): {sample}{more}"
                                )
                            await send_log(
                                f"[{target_object}] {len(rejected)} record(s) not sent because of unsynced picklist "
                                f"values; they are listed as failed. All other records continue."
                            )
                    dedupe_key = ""
                    if pass_op in ("update", "upsert") and ext_id_field:
                        dedupe_key = "external_id" if target_crm == "zendesk" else ext_id_field

                    pass_started = time.perf_counter()
                    await runner.run_pass(PassSpec(
                        job_idx=job_index, pass_no=pass_no, pass_name=pass_name, op_mode=pass_op,
                        target_object=target_object, ext_id_field=ext_id_field, segment_size=segment_size,
                        payload=payload_data, source_records=source_records, migrator=target_migrator,
                        options_base=options_base, dedupe_key_field=dedupe_key,
                        correlation_field=(job.get("correlationField") or "") if pass_op == "insert" else "",
                        parent_job_idx=(job_index if pass_no == 2 else parent_job_idx if pass_no == 3 else None),
                        precheck_errors=coerce_errors,
                    ))
                    if target_crm == "salesforce":
                        await send_log(
                            f"[{target_object}] Timing: {pass_name} upload and checkpoint took "
                            f"{time.perf_counter() - pass_started:.2f}s."
                        )

                # ---------------- id mapping ----------------
                job_success_records = store.job_success_records(job_index)
                job_id_map = {
                    (rec.get("Id") or rec.get("id")): rec.get("Target_Id")
                    for rec in job_success_records
                    if (rec.get("Id") or rec.get("id")) and rec.get("Target_Id")
                }
                if job_id_map:
                    saved_count = IdMappingService.save_mappings(
                        user_id, source_crm, target_crm, target_object, list(job_id_map.items()),
                        source_instance=source_instance, target_instance=target_instance,
                    )
                    await send_log(f"[{target_object}] Saved {saved_count} source->target Id mapping(s) for future reference lookups.")

                # ---------------- files & attachments (any CRM pair with file adapters) ----------------
                if (migrate_attachments or migrate_files) and not store.files_done(job_index):
                    if job.get("isPass3Patch", False):
                        await send_log(f"[{target_object}] File migration skipped for this pass (reference patch pass, not the primary sync).")
                    elif source_crm not in FILE_MIGRATION_CRMS or target_crm not in FILE_MIGRATION_CRMS:
                        await send_log(f"[{target_object}] File migration skipped: {source_crm} -> {target_crm} is not supported (supported: {', '.join(sorted(FILE_MIGRATION_CRMS))}).")
                    elif not job_id_map:
                        await send_log(
                            f"[{target_object}] File migration skipped: no source Id was found on synced records. "
                            f"Sample record keys: {list(job_success_records[0].keys()) if job_success_records else 'N/A'}"
                        )
                    else:
                        scoped_id_map = await resolve_file_migration_scope(
                            websocket, client, source_creds, target_creds, user_id,
                            job_id_map, target_object, job_index,
                            migrate_attachments, migrate_files, send_log,
                            source_crm=source_crm, target_crm=target_crm, source_object=source_object,
                        )
                        if not scoped_id_map:
                            await send_log(f"[{target_object}] No records in scope for file migration -- skipping this pass.")
                        else:
                            await send_log(f"[{target_object}] Starting file/attachment migration for {len(scoped_id_map)} synced record(s)...")
                            saved = store.get_file_checkpoint(job_index)
                            checkpoint = FileMigrationCheckpoint(
                                migrated_attachment_ids=set(saved["attachments"]),
                                migrated_content_version_ids=set(saved["contentVersions"]),
                            )
                            try:
                                file_results = await FILE_MIGRATOR.migrate_files_for_batch(
                                    client, source_creds, target_creds, str(user_id), scoped_id_map,
                                    migrate_attachments, migrate_files, send_log,
                                    source_crm=source_crm, target_crm=target_crm,
                                    source_object=source_object, target_object=target_object,
                                    strategy=effective_strategy(source_crm, target_crm, "bulk_zip"),
                                    checkpoint=checkpoint,
                                )
                            finally:
                                # also runs when the pass is interrupted, so a resume skips files already copied
                                store.save_file_checkpoint(
                                    job_index, checkpoint.migrated_attachment_ids, checkpoint.migrated_content_version_ids
                                )
                            await send_log(
                                f"[{target_object}] Files complete — "
                                f"Attachments: {file_results['attachments']['success']} ok / {file_results['attachments']['error']} failed, "
                                f"Files: {file_results['files']['success']} ok / {file_results['files']['error']} failed."
                            )
                            await websocket.send_json({
                                "status": "Running",
                                "fileMigrationJobResult": {
                                    "targetObject": target_object,
                                    "attachmentsSuccess": file_results["attachments"]["success"],
                                    "attachmentsError": file_results["attachments"]["error"],
                                    "filesSuccess": file_results["files"]["success"],
                                    "filesError": file_results["files"]["error"],
                                    "deferredRecordCount": max(0, len(job_id_map) - len(scoped_id_map)),
                                },
                            })
                            # remember failed files so "Retry failed" can re-run this job's file pass
                            _file_failed = ((file_results.get("attachments") or {}).get("error", 0)
                                            + (file_results.get("files") or {}).get("error", 0))
                            if _file_failed:
                                store.set_kv(f"file_failures:{job_index}", str(_file_failed))
                            else:
                                store.delete_kv(f"file_failures:{job_index}")
                            if file_results.get("apiLimitReached"):
                                raise ApiQuotaExhausted("The daily API limit was reached during file migration.")
                    store.mark_files_done(job_index)

                store.mark_job_done(job_index)
                await websocket.send_json({
                    "jobCompleted": {"jobIndex": job_index, "targetObject": target_object}
                })

            # ---------------- final report: latest state of every row, across resumes ----------------
            await websocket.send_json({"log": "QUEUE COMPLETE! Building final payload...", "status": "Processing"})
            success, errors, skipped = store.collect_results()
            safe_success_data, formatted_errors, formatted_skipped = _format_results_for_ui(success, errors, skipped)

            last_idx = len(execution_queue) - 1
            last_job = execution_queue[last_idx]
            last_meta = store.get_job_meta(last_idx)
            report_urls = {}
            retry_summary = None
            if mode == "retry_failed":
                retry_summary = {
                    "attempted": retry_attempted,
                    "recovered": max(0, len(safe_success_data) - retry_baseline_success),
                    "stillFailing": len(formatted_errors),
                }
            _kind = store.run_kind_info()
            report_scopes = []
            for index, report_job in enumerate(execution_queue):
                report_meta = store.get_job_meta(index)
                report_scopes.append({
                    "source_object": report_job.get("sourceObject") or report_job.get("sheetName") or "",
                    "target_object": report_job.get("targetObject") or "",
                    "operation_mode": report_job.get("operationMode") or "insert",
                    "source_mode": report_meta.get("sourceMode"),
                    "migration_mode": "CSV / Excel Upload" if source_crm == "csv" else "Direct API Sync",
                    "actual_query_used": report_meta.get("actualQueryUsed"),
                    "extraction_query": (report_job.get("extractionQuery") or "").strip(),
                    "time_filter": report_job.get("migrationTimeFilter"),
                })
            try:
                await websocket.send_json({"log": "Generating Audit Reports (PDF & CSV)...", "status": "Finalizing"})
                report_urls = await _run_blocking_with_heartbeat(
                    websocket,
                    AuditService.generate_and_save_reports,
                    "Still saving audit reports - the network looks slow, retrying...",
                    user_id=user_id,
                    session_id=last_meta.get("sessionId") or f"direct_{str(uuid.uuid4())[:8]}",
                    source_crm=source_crm,
                    target_crm=target_crm,
                    target_object=last_job.get("targetObject"),
                    op_mode=last_job.get("operationMode", "insert"),
                    auth_token=auth_token,
                    success_data=safe_success_data,
                    error_data=formatted_errors,
                    skipped_count=len(formatted_skipped),
                    extraction_query=(last_job.get("extractionQuery") or "").strip(),
                    time_filter=last_job.get("migrationTimeFilter"),
                    user_email=user_email,
                    user_name=user_name,
                    source_mode=last_meta.get("sourceMode", "Direct API Sync"),
                    source_object=last_job.get("sourceObject") or last_job.get("sheetName") or "",
                    actual_query_used=last_meta.get("actualQueryUsed"),
                    run_id=store.run_id,
                    run_kind=_kind["runKind"],
                    retry_round=_kind["retryRound"],
                    parent_run_id=store._run_row()["parent_run_id"],
                    resume_count=_kind["resumeCount"],
                    retry_summary=retry_summary,
                    scope_items=report_scopes,
                )
            except Exception:
                logger.exception("Failed to generate/persist migration reports for run %s", store.run_id)
                report_urls = {}

            if report_urls.get("pending"):
                await websocket.send_json({
                    "log": "The network blocked the report upload. Your PDF/CSV reports are saved on the server and "
                           "will sync to History automatically as soon as the connection works (open Migration History to retry now).",
                    "status": "Finalizing",
                })

            if retry_summary:
                await websocket.send_json({
                    "log": f"Retry result: {retry_summary['recovered']} of {retry_summary['attempted']} record(s) recovered, "
                           f"{retry_summary['stillFailing']} still failing.",
                    "status": "Finalizing",
                })
            _file_failures = store.file_failure_total()
            if _file_failures:
                await websocket.send_json({
                    "log": f"{_file_failures} file/attachment(s) could not be copied. Use Retry failed to try them again.",
                    "status": "Finalizing",
                })
            final_status = "completed"
            store.clear_stop_reason()
            store.set_status("completed")
            large_file_run = any(q.get("sourceFileId") for q in execution_queue)
            final_message = {
                "status": "Finished",
                "log": f"Migration completed! {len(safe_success_data)} records successful, "
                       f"{len(formatted_skipped)} skipped (no match), {len(formatted_errors)} failed.",
                "reportUrls": report_urls,
                "runId": store.run_id,
                "retryable": len(formatted_errors) > 0 or store.file_failure_total() > 0,
                "retrySummary": retry_summary,
            }
            if large_file_run:
                final_message["resultCounts"] = {
                    "success": len(safe_success_data),
                    "failed": len(formatted_errors),
                    "skipped": len(formatted_skipped),
                }
            else:
                final_message.update({
                    "successData": safe_success_data,
                    "errorData": formatted_errors,
                    "skippedData": formatted_skipped,
                })
            await websocket.send_json(final_message)
        await websocket.close()

    except DiskSpaceLow as e:
        _note_stop(store, "disk_full", str(e))
        await websocket.send_json({
            "log": f"Run paused: {e} Everything finished so far is saved.",
            "status": "Interrupted", "runId": store.run_id if store else None, "resumable": True,
        })
        await websocket.close()
    except CheckpointWriteFailed as e:
        _note_stop(store, "checkpoint_failed", str(e))
        await websocket.send_json({
            "log": f"SYSTEM STOP: {e}",
            "status": "Interrupted", "runId": store.run_id if store else None, "resumable": True,
        })
        await websocket.close()
    except (WebSocketDisconnect, RunInterrupted):
        logger.info("Run %s interrupted (client left or cancelled); checkpoint is intact.", getattr(store, "run_id", None))
        if store is not None and store.get_kv("cancel") != "1":
            _note_stop(store, "client_left", "The browser tab was closed or the connection dropped. Everything finished so far is saved.")
        if store is not None and store.get_kv("cancel") == "1":
            await websocket.send_json({"log": "Run cancelled.", "status": "Cancelled", "runId": store.run_id})
        await websocket.close()
    except (ApiQuotaExhausted, CircuitOpen) as e:
        _note_stop(store, "quota" if isinstance(e, ApiQuotaExhausted) else "crm_unavailable", str(e))
        await websocket.send_json({
            "log": f"Run paused: {e} Everything finished so far is saved -- resume once the limit resets or the CRM recovers.",
            "status": "Interrupted", "runId": store.run_id if store else None, "resumable": True,
        })
        await websocket.close()
    except HTTPException as e:
        _note_stop(store, "session_expired" if is_crm_session_expired(e) else "error",
                   "CRM login expired; log in again to the same org and resume." if is_crm_session_expired(e) else e.detail)
        if is_crm_session_expired(e):
            side = (e.detail or {}).get("side")
            await websocket.send_json(_session_expired_payload([side] if side else ["source", "target"], "Failed"))
        else:
            await websocket.send_json({
                "log": f"SYSTEM CRASH: {e.detail}. Progress is saved; you can resume this run.",
                "status": "Interrupted", "runId": store.run_id if store else None, "resumable": store is not None,
            })
        await websocket.close()
    except Exception as e:
        traceback.print_exc()
        _note_stop(store, "error", str(e))
        await websocket.send_json({
            "log": f"SYSTEM CRASH: {str(e)}. Progress is saved; you can resume this run.",
            "status": "Interrupted", "runId": store.run_id if store else None, "resumable": store is not None,
        })
        await websocket.close()
    finally:
        if heartbeat_task:
            heartbeat_task.cancel()
        if store is not None:
            try:
                if lock_held:
                    try:
                        if final_status == "interrupted" and store.get_kv("cancel") == "1":
                            final_status = "cancelled"
                        store.set_status(final_status)
                    except Exception:
                        logger.exception("Could not record final status %r for run %s", final_status, store.run_id)
                    try:
                        store.release_lock(lock_owner)
                    except Exception:
                        logger.exception("Could not release the lock of run %s (it expires on its own)", store.run_id)
            finally:
                store.close()


# ==========================================
# MASSIVE STREAMING VALIDATION (WS)
# ==========================================
@router.websocket("/ws/validate-stream")
async def websocket_validate_stream(websocket: WebSocket):
    if not is_allowed_origin(websocket.headers.get("origin")):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    
    try:
        payload = await websocket.receive_json()
        auth_token = websocket.cookies.get(ACCESS_COOKIE_NAME)
        try:
            user = get_user_from_token(auth_token) if auth_token else None
        except HTTPException:
            user = None
        if not user:
            await websocket.send_json({"log": "FATAL: Invalid or expired session.", "status": "Validation Failed"})
            await websocket.close()
            return
        user_id = user.id
        user_email = getattr(user, "email", None)
        user_name = (getattr(user, "user_metadata", None) or {}).get("full_name")

        is_revalidation = payload.get("isRevalidation", False)
        session_id = payload.get("sessionId", "")

        # --- RE-VALIDATION ROUTE ---
        if is_revalidation and session_id:
            db_path = get_db_path(session_id) 
            if not validation_session_is_owned(db_path, user_id):
                await websocket.send_json({"log": "Error: Staging session expired.", "status": "Validation Failed"})
                await websocket.close()
                return

            fixed_records = payload.get("fixedRecords", [])
            query = payload.get("query", "").strip()
            mappings = _defer_foreign_references(payload.get("mappings", []), _parse_session_id(session_id)[0])
            dedupe_key = payload.get("dedupeKey", "")
            sf_rules = payload.get("sfRules", {})
            target_crm = payload.get("targetCrmId", "salesforce").lower()
            time_filter = payload.get("migrationTimeFilter")
            op_mode = payload.get("operationMode", "insert")

            fls_violations = find_non_writable_mapped_fields(mappings, sf_rules, op_mode)
            if fls_violations:
                await websocket.send_json({
                    "log": f"Field-Level Access Denied: {len(fls_violations)} mapped field(s) can't be "
                           f"written by the connected {target_crm.capitalize()} user.",
                    "status": "Validation Failed",
                    "fieldAccessErrors": fls_violations
                })
                await websocket.close()
                return

            await websocket.send_json({"log": "System: Re-validating UI fixes...", "status": "Validating"})

            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            db_ids_to_delete = [rec.pop("_db_id") for rec in fixed_records if "_db_id" in rec]

            chunk_result = process_validation_batch(fixed_records, mappings, dedupe_key, sf_rules, "", target_crm)

            if db_ids_to_delete:
                placeholders = ','.join(['?'] * len(db_ids_to_delete))
                cursor.execute(f"DELETE FROM records WHERE id IN ({placeholders})", db_ids_to_delete)

            valid_inserts = [(True, json.dumps(rec), "") for rec in chunk_result.get("validRecords", [])]
            invalid_inserts = [(False, json.dumps(rec["originalRow"]), rec["errors"]) for rec in chunk_result.get("invalidRecords", [])]

            conn.executemany("INSERT INTO records (is_valid, data, errors) VALUES (?, ?, ?)", valid_inserts)
            conn.executemany("INSERT INTO records (is_valid, data, errors) VALUES (?, ?, ?)", invalid_inserts)
            conn.commit()

            cursor.execute("SELECT COUNT(*) FROM records")
            total_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM records WHERE is_valid = 1")
            valid_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM records WHERE is_valid = 0")
            invalid_count = cursor.fetchone()[0]

            cursor.execute("SELECT id, data, errors FROM records WHERE is_valid = 0 LIMIT 500")
            all_invalid_records = [{"originalRow": dict(json.loads(row[1]), _db_id=row[0]), "errors": row[2]} for row in cursor.fetchall()]

            conn.close()

            validation_stats = {"total": total_count, "valid": valid_count, "invalid": invalid_count, "duplicates": chunk_result["stats"].get("duplicates", 0)}

            parsed_source_crm, parsed_object = _parse_session_id(session_id)
            _persist_validation_history(
                user_id=user_id, session_id=session_id,
                source_crm=parsed_source_crm, target_crm=target_crm, target_object=parsed_object,
                stats=validation_stats, db_path=db_path, auth_token=auth_token,
                user_email=user_email, user_name=user_name,
            )

            await websocket.send_json({
                "log": f"Re-validation Complete: Fixed {len(valid_inserts)} records.",
                "status": "Validation Passed" if invalid_count == 0 else "Validation Warning",
                "stats": validation_stats,
                "invalidRecords": all_invalid_records,
                "sessionId": session_id
            })
            await websocket.close()
            return

        # --- INITIAL VALIDATION ROUTE (DYNAMIC) ---
        source_crm = payload.get("crmId", "").lower()
        target_crm = payload.get("targetCrmId", "salesforce").lower()
        obj_name = payload.get("objectName", "")
        query = payload.get("query", "").strip()
        mappings = _defer_foreign_references(payload.get("mappings", []), source_crm)
        dedupe_key = payload.get("dedupeKey", "")
        sf_rules = payload.get("sfRules", {})
        time_filter = payload.get("migrationTimeFilter")
        op_mode = payload.get("operationMode", "insert")

        fls_violations = find_non_writable_mapped_fields(mappings, sf_rules, op_mode)
        if fls_violations:
            await websocket.send_json({
                "log": f"Field-Level Access Denied: {len(fls_violations)} mapped field(s) can't be "
                       f"written by the connected {target_crm.capitalize()} user.",
                "status": "Validation Failed",
                "fieldAccessErrors": fls_violations
            })
            await websocket.close()
            return

        live = await _resolve_live_credentials(websocket, user_id, [("source", source_crm)], "Validation Failed")
        if live is None:
            return  # client was told to log in again
        source_creds = live["source"]
        source_migrator = MIGRATORS.get(source_crm)

        async def send_log(msg: str, status: str = "Running"):
            await websocket.send_json({"log": msg, "status": status})

        safe_obj = ''.join(e for e in obj_name if e.isalnum()).lower() or "unknown"
        session_id = f"{source_crm}_{safe_obj}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{str(uuid.uuid4())[:8]}"
        
        db_path = get_db_path(session_id)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS records (id INTEGER PRIMARY KEY AUTOINCREMENT, is_valid BOOLEAN, data TEXT, errors TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS session_meta (key TEXT PRIMARY KEY, value TEXT)")
        set_validation_session_owner(conn, user_id)
        conn.commit()
        
        aggregate_stats = {"total": 0, "valid": 0, "invalid": 0, "duplicates": 0}
        await send_log(f"System: Initializing Streaming Validation...", "Connecting")

        async with httpx.AsyncClient(timeout=60.0) as client:
            try:
                # 1. DYNAMIC API EXTRACTION
                scope_ctx = None
                if ParentScopeService.has_scope(query):
                    _tgt = CrmService.get_active_crm_credentials(user_id, target_crm, "target")
                    scope_ctx = ScopeContext(
                        user_id, source_crm, target_crm,
                        source_creds.get("instance_url") or source_creds.get("api_domain") or source_creds.get("subdomain"),
                        _tgt.get("instance_url") or _tgt.get("api_domain") or _tgt.get("subdomain"),
                    )
                if scope_ctx:
                    extract_result = await ParentScopeService.extract(
                        source_migrator, client, source_creds, obj_name, query, mappings, send_log, time_filter, scope_ctx
                    )
                else:
                    extract_result = await source_migrator.extract(
                        client, source_creds, obj_name, query, mappings, send_log, time_filter
                    )

                if isinstance(extract_result, tuple):
                    raw_records, validation_query_used = extract_result
                else:
                    raw_records, validation_query_used = extract_result, None

                if validation_query_used:
                    conn.execute(
                        "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('query_used', ?)",
                        (validation_query_used,),
                    )
                    conn.commit()
                
                if not raw_records:
                    conn.close()
                    _persist_validation_history(
                        user_id=user_id, session_id=session_id,
                        source_crm=source_crm, target_crm=target_crm, target_object=obj_name,
                        stats=aggregate_stats, db_path=db_path, auth_token=auth_token,
                        user_email=user_email, user_name=user_name,
                    )
                    await send_log("No records found matching criteria.", "Validation Passed")
                    await websocket.close()
                    return
                
                # 2. BATCH VALIDATE AND DB INSERTION
                chunks = list(chunk_dataset(raw_records, 1000))
                for chunk in chunks:
                    chunk_result = process_validation_batch(chunk, mappings, dedupe_key, sf_rules, "", target_crm)
                    
                    valid_inserts = [(True, json.dumps(rec), "") for rec in chunk_result.get("validRecords", [])]
                    invalid_inserts = [(False, json.dumps(rec["originalRow"]), rec["errors"]) for rec in chunk_result.get("invalidRecords", [])]
        
                    conn.executemany("INSERT INTO records (is_valid, data, errors) VALUES (?, ?, ?)", valid_inserts)
                    conn.executemany("INSERT INTO records (is_valid, data, errors) VALUES (?, ?, ?)", invalid_inserts)
                    conn.commit()
                    
                    aggregate_stats["total"] += chunk_result["stats"]["total"]
                    aggregate_stats["valid"] += chunk_result["stats"]["valid"]
                    aggregate_stats["invalid"] += chunk_result["stats"]["invalid"]
                    aggregate_stats["duplicates"] += chunk_result["stats"]["duplicates"]

                    await send_log(f"Validated {aggregate_stats['total']} records so far...", "Validating")

            except Exception as e:
                await send_log(f"Validation Extraction Failed: {str(e)}", "Validation Failed")
                await websocket.close()
                return

        # 3. INITIAL UI ERRORS
        cursor = conn.cursor()
        cursor.execute("SELECT id, data, errors FROM records WHERE is_valid = 0 LIMIT 500")
        all_invalid_records = [{"originalRow": dict(json.loads(row[1]), _db_id=row[0]), "errors": row[2]} for row in cursor.fetchall()]


        conn.close()

        _persist_validation_history(
            user_id=user_id, session_id=session_id,
            source_crm=source_crm, target_crm=target_crm, target_object=obj_name,
            stats=aggregate_stats, db_path=db_path, auth_token=auth_token,
            user_email=user_email, user_name=user_name,
        )

        await websocket.send_json({
            "log": f"Stream Validation Complete: {aggregate_stats['total']} total records.",
            "status": "Validation Passed" if aggregate_stats["invalid"] == 0 else "Validation Warning",
            "stats": aggregate_stats,
            "invalidRecords": all_invalid_records,
            "sessionId": session_id
        })
        await websocket.close()
        
    except WebSocketDisconnect:
        pass
    except HTTPException as e:
        try:
            if is_crm_session_expired(e):
                side = (e.detail or {}).get("side")
                await websocket.send_json(_session_expired_payload([side] if side else ["source"], "Validation Failed"))
            else:
                await websocket.send_json({"log": f"Stream Crash: {e.detail}", "status": "Validation Failed"})
            await websocket.close()
        except Exception:
            pass
    except Exception as e:
        import traceback
        traceback.print_exc()
        try:
            await websocket.send_json({"log": f"Stream Crash: {str(e)}", "status": "Validation Failed"})
            await websocket.close()
        except: pass


# ==========================================
# ROUTE: DOWNLOAD FULL AUDIT REPORT (CSV)
# ==========================================
@router.get("/api/audit/download/{session_id}")
async def download_validation_audit(session_id: str, type: str = 'valid', current_user = Depends(get_current_user)):
    db_path = get_db_path(session_id)
    
    if not validation_session_is_owned(db_path, current_user.id):
        raise HTTPException(status_code=404, detail="Validation session not found.")

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    is_valid = 1 if type == 'valid' else 0
    cursor.execute("SELECT data, errors FROM records WHERE is_valid = ?", (is_valid,))
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        raise HTTPException(status_code=404, detail=f"No {type} records available.")

    all_records = []
    fieldnames = set()
    for row in rows:
        rec = json.loads(row[0])
        if type == 'invalid':
            rec['Validation_Errors'] = row[1]
            
        fieldnames.update(rec.keys())
        all_records.append(rec)
    
    fieldnames = list(fieldnames)
    if 'Validation_Errors' in fieldnames:
        fieldnames.remove('Validation_Errors')
        fieldnames.insert(0, 'Validation_Errors')

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writerow(spreadsheet_safe_header(fieldnames))
    writer.writerows(spreadsheet_safe_row(record) for record in all_records)
    
    output.seek(0)
    
    headers = {
        'Content-Disposition': f'attachment; filename="Validation_Audit_{type.capitalize()}_{session_id}.csv"'
    }
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers=headers)


# =========================================================
# FETCH OBJECT RECORD COUNT (With Silent Token Refresh)
# =========================================================
@router.get("/api/metadata/{crm_id}/count/{object_name}")
async def get_crm_object_count(
    crm_id: str,
    object_name: str,
    role: str = "source",
    query: str = "",
    timeFilter: str = "",
    targetCrmId: str = "",   # required only when the query uses {{MIGRATED:<Object>}}
    current_user = Depends(get_current_user)
):
    crm_lower = crm_id.lower()
    creds = CrmService.get_active_crm_credentials(current_user.id, crm_lower, role)

    time_filter = None
    if timeFilter:
        try:
            time_filter = json.loads(timeFilter)
        except (json.JSONDecodeError, TypeError):
            raise HTTPException(status_code=400, detail="timeFilter must be valid JSON.")

    scoped_queries = None
    scope_limit = None
    scope_approximate = False
    if ParentScopeService.has_scope(query):
        if not targetCrmId:
            raise HTTPException(status_code=400, detail="targetCrmId is required when the query uses {{MIGRATED:<Object>}}.")
        tgt = CrmService.get_active_crm_credentials(current_user.id, targetCrmId.lower(), "target")
        scope_ctx = ScopeContext(
            current_user.id, crm_lower, targetCrmId,
            creds.get("instance_url") or creds.get("api_domain") or creds.get("subdomain"),
            tgt.get("instance_url") or tgt.get("api_domain") or tgt.get("subdomain"),
        )
        try:
            if crm_lower == "zendesk":
                scoped_queries = ParentScopeService.plan_zendesk(query, scope_ctx, object_name).queries
                scope_approximate = True
            else:
                scoped_queries, scope_limit, _ = ParentScopeService.expand(query, scope_ctx)
                scope_approximate = len(scoped_queries) > 1 and bool(re.search(r"(?i)\bor\b", query))
        except ParentScopeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    async def _fetch(token):
        creds["access_token"] = token
        if scoped_queries:
            gate = asyncio.Semaphore(5)

            async def _count_one(q: str) -> int:
                async with gate:
                    return int(await CrmQueryService.get_object_count(creds, object_name, crm_lower, q, time_filter) or 0)

            total = sum(await asyncio.gather(*(_count_one(q) for q in scoped_queries)))
            return min(total, scope_limit) if scope_limit else total
        return await CrmQueryService.get_object_count(creds, object_name, crm_lower, query, time_filter)

    try:
        count = await _fetch(creds["access_token"])
        return {"count": count, "approximate": scope_approximate}
    except HTTPException as e:
        if e.status_code == 401:
            try:
                new_token = await CrmService.refresh_crm_token(current_user.id, crm_lower, role)
            except HTTPException as refresh_err:
                if refresh_err.status_code == 401:
                    raise crm_session_expired(crm_lower, role)
                raise
            count = await _fetch(new_token)
            return {"count": count, "approximate": scope_approximate}
        raise e


@router.post("/api/admin/staging/cleanup")
async def trigger_staging_cleanup(
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    current_user = Depends(get_current_user)
):
    if max_age_hours <= 0:
        raise HTTPException(status_code=400, detail="max_age_hours must be positive.")
    return cleanup_stale_staging_databases(max_age_hours=max_age_hours)