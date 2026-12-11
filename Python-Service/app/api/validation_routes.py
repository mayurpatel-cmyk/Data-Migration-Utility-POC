import json
import os
import tempfile
import shutil
import pandas as pd
from openpyxl import load_workbook
from fastapi import APIRouter, File, UploadFile, Form, HTTPException, Request, Depends, Query
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from app.services.validator_service import process_validation_batch
from app.services.validation_session_access import validation_session_is_owned
from app.services.file_validation_service import (
    cancel_validation_job,
    export_results,
    get_export_filename,
    get_invalid_page,
    get_validation_job,
    revalidate_records,
    stage_validation_upload,
    start_validation_job,
    validate_staged_file,
)
from app.api.dependencies.auth import get_current_user
import glob
from datetime import datetime

router = APIRouter()


def _staged_payload(payload) -> tuple[str, dict]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Validation request must be an object.")
    config = payload.get("config")
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="Invalid validation configuration.")
    return payload.get("fileId"), config


@router.post("/api/python/validate-staged/start")
async def start_staged_validation(request: Request, current_user=Depends(get_current_user)):
    """Starts validation in a background worker and returns immediately; poll /status for progress."""
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid validation request.")
    file_id, config = _staged_payload(payload)
    return await run_in_threadpool(start_validation_job, str(current_user.id), file_id, config)


@router.get("/api/python/validate-staged/{job_id}/status")
async def staged_validation_status(job_id: str, current_user=Depends(get_current_user)):
    return await run_in_threadpool(get_validation_job, str(current_user.id), job_id)


@router.post("/api/python/validate-staged/{job_id}/cancel")
async def staged_validation_cancel(job_id: str, current_user=Depends(get_current_user)):
    return await run_in_threadpool(cancel_validation_job, str(current_user.id), job_id)


@router.post("/api/python/validate-staged")
async def validate_staged_batch(request: Request, current_user=Depends(get_current_user)):
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid validation request.")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Validation request must be an object.")

    file_id = payload.get("fileId")
    config = payload.get("config")
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="Invalid validation configuration.")

    try:
        return await run_in_threadpool(validate_staged_file, str(current_user.id), file_id, config)
    except HTTPException:
        raise
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not validate the uploaded file: {exc}")


@router.get("/api/python/validation/{validation_id}/invalid-records")
async def get_invalid_validation_records(
    validation_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user=Depends(get_current_user),
):
    return get_invalid_page(str(current_user.id), validation_id, offset, limit)


@router.post("/api/python/validation/{validation_id}/revalidate")
async def revalidate_staged_records(
    validation_id: str,
    request: Request,
    current_user=Depends(get_current_user),
):
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid re-validation request.")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Re-validation request must be an object.")
    records = payload.get("records")
    if not isinstance(records, list) or not records:
        raise HTTPException(status_code=400, detail="At least one edited record is required.")
    if len(records) > 200:
        raise HTTPException(status_code=400, detail="Re-validation is limited to 200 records per request.")
    try:
        return revalidate_records(str(current_user.id), validation_id, records)
    except HTTPException:
        raise
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not re-validate the edited records: {exc}")


@router.get("/api/python/validation/{validation_id}/export/{state}")
async def export_validation_results(
    validation_id: str,
    state: str,
    current_user=Depends(get_current_user),
):
    if state not in ("valid", "invalid", "duplicates"):
        raise HTTPException(status_code=400, detail="Unsupported validation export state.")
    content = await run_in_threadpool(export_results, str(current_user.id), validation_id, state)
    filename = await run_in_threadpool(get_export_filename, str(current_user.id), validation_id, state)
    return StreamingResponse(
        content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",   # nginx: stream, do not buffer the whole export
        },
    )
# ==========================================
# ROUTE 1: FAST HEADER EXTRACTION (CSV/EXCEL)
# ==========================================
@router.post("/api/python/extract-headers")
async def extract_headers(file: UploadFile = File(...), current_user=Depends(get_current_user)):
    ext = os.path.splitext(file.filename)[1].lower()
    
    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
    temp_file_name = temp_file.name
    temp_file.close() 
    
    try:
        with open(temp_file_name, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        sheets = []
        headers_map = {}

        if ext == '.csv':
            df = pd.read_csv(temp_file_name, nrows=0)
            sheets = ["Sheet1"]
            headers_map["Sheet1"] = df.columns.tolist()
            
        elif ext in ['.xlsx', '.xls']:
            wb = load_workbook(temp_file_name, read_only=True, data_only=True)
            sheets = wb.sheetnames
            for sheet in sheets:
                ws = wb[sheet]
                first_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), [])
                headers_map[sheet] = [str(h) if h is not None else f"Unnamed_{i}" for i, h in enumerate(first_row)]
            wb.close()
        else:
            raise HTTPException(status_code=400, detail="Unsupported file format.")

        return {
            "sheets": sheets,
            "headersMap": headers_map
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
        
    finally:
        file.file.close()
        if os.path.exists(temp_file_name):
            try:
                os.remove(temp_file_name)
            except PermissionError:
                pass


# ==========================================
# ROUTE 2: MASSIVE DATA VALIDATION (CHUNKS)
# ==========================================
@router.post("/api/python/validate")
async def validate_batch(
    file: UploadFile = File(...),
    config: str = Form(...),
    current_user=Depends(get_current_user),
):
    try:
        payload = json.loads(config)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid configuration format")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Validation configuration must be an object.")

    try:
        file_id = await stage_validation_upload(
            str(current_user.id),
            file.filename or "",
            file.read,
        )
        return await run_in_threadpool(validate_staged_file, str(current_user.id), file_id, payload)
    except HTTPException:
        raise
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not validate the uploaded file: {exc}")
    finally:
        file.file.close()


# ==========================================
# ROUTE 3: QUICK RE-VALIDATION (JSON)
# ==========================================
@router.post("/api/python/revalidate")
async def revalidate_batch_json(request: Request, current_user=Depends(get_current_user)):
    payload = await request.json()
    records = payload.get("records", [])
    mappings = payload.get("mappings", [])
    dedupe_key = payload.get("dedupeKey", "")
    sf_rules = payload.get("sfRules", {})
    date_format = payload.get("dateFormat", "")
    
    # --- 5: Extract Dynamic CRM ---
    target_crm = payload.get("targetCrmId", "salesforce")

    # --- 6: Pass target_rules and target_crm to the processor ---
    result = process_validation_batch(
        records=records, 
        mappings=mappings, 
        dedupe_key=dedupe_key,  
        target_rules=sf_rules,
        date_format=date_format,
        target_crm=target_crm
    )
    
    return result

# ==========================================
# ROUTE 4: FETCH ACTIVE SESSIONS
# ==========================================
@router.get("/api/validation/sessions")
async def get_active_sessions(current_user = Depends(get_current_user)):
    """Return only recoverable validation sessions owned by the authenticated user."""
    base_dir = os.path.join(os.getcwd(), "SureShift_staging_databases")
    sessions = []
    
    if not os.path.exists(base_dir):
        return {"sessions": sessions}
    
    for filepath in glob.glob(f"{base_dir}/*/*/*.db"):
        if not validation_session_is_owned(filepath, current_user.id):
            continue
        filename = os.path.basename(filepath)
        session_id = filename.replace('.db', '')
        parts = session_id.split('_')
        
        if len(parts) >= 4:
            crm = parts[0]
            obj = parts[1]
            date_str = f"{parts[2][:4]}-{parts[2][4:6]}-{parts[2][6:]} {parts[3][:2]}:{parts[3][2:4]}"
            
            stats = os.stat(filepath)
            size_mb = round(stats.st_size / (1024 * 1024), 2)
            
            sessions.append({
                "sessionId": session_id,
                "crm": crm.capitalize(),
                "object": obj.capitalize(),
                "date": date_str,
                "sizeMb": size_mb,
                "timestamp": stats.st_mtime
            })
            
    sessions.sort(key=lambda x: x["timestamp"], reverse=True)
    return {"sessions": sessions[:10]}