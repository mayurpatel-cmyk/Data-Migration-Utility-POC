import logging
import uuid
import csv
import io
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from fastapi.responses import StreamingResponse

from app.api.dependencies.auth import get_current_user
from app.services.run_access import RunAccess
from app.services.store import BASE_RUNS_DIR, RunForbidden, RunNotFound, RunStore
from app.utils.csv_safety import spreadsheet_safe_cell, spreadsheet_safe_header
from app.utils.thread_affine_stream import stream_in_one_thread

logger = logging.getLogger(__name__)
router = APIRouter()


def _open_run(user_id: str, run_id: str) -> RunStore:
    """Owner, or a colleague connected to the same org(s). 404 for everything else: don't reveal run ids."""
    try:
        return RunAccess.open(user_id, run_id)
    except RunNotFound:
        logger.warning("[RUNS] %s not found for user %s (looked under %s) - file missing, deleted by cleanup, or server started from another folder.",
                       run_id, user_id, BASE_RUNS_DIR)
    except RunForbidden:
        logger.warning("[RUNS] %s exists but user %s is not its owner and is not connected to the same org(s).", run_id, user_id)
    except ValueError:
        logger.warning("[RUNS] invalid run id %r", run_id)
    raise HTTPException(status_code=404, detail={"code": "RUN_NOT_FOUND", "message": "This run is no longer available."})


def _editor(user) -> str:
    return getattr(user, "email", None) or str(user.id)


@contextmanager
def _edit_lock(store: RunStore):
    """
    Hold the run lock for the duration of an edit. The old "check status, then write" left a window in which a
    Resume could start between the check and the write. Taking the lock closes it atomically (BEGIN IMMEDIATE),
    and set_running=False keeps the run's status (e.g. 'completed') untouched.
    """
    owner = f"edit-{uuid.uuid4().hex}"
    if not store.acquire_lock(owner, ttl=60.0, set_running=False):
        raise HTTPException(status_code=409, detail="This run is active in another session. Wait for it to stop, then edit.")
    try:
        yield
    finally:
        store.release_lock(owner)


@router.get("/api/runs")
def list_runs(current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """The caller's own runs."""
    runs = [
        r for r in RunStore.list_runs(current_user.id)
        if r["counts"] or r["status"] in ("completed", "running")
    ]
    return {"success": True, "runs": runs}


@router.get("/api/runs/recoverable")
def recoverable_runs(current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """
    Unfinished / failed runs on the org pair this user is connected to RIGHT NOW: their own, and runs another
    user of the same org left behind. Call this after login / when the migration page opens.
    """
    return {"success": True, "runs": RunAccess.recoverable(current_user.id)}


@router.get("/api/runs/{run_id}")
def get_run(run_id: str, current_user=Depends(get_current_user)) -> Dict[str, Any]:
    store = _open_run(current_user.id, run_id)
    try:
        summary = store.summary()
        summary["isMine"] = store.user_id == str(current_user.id)
        return {"success": True, **summary, "jobs": store.job_progress(), "jobColumns": store.job_columns()}
    finally:
        store.close()


@router.get("/api/runs/{run_id}/export/{state}")
def export_run_results(run_id: str, state: str, current_user=Depends(get_current_user)):
    if state not in ("success", "error"):
        raise HTTPException(status_code=400, detail="state must be 'success' or 'error'.")

    _open_run(current_user.id, run_id).close()   # 404 / access check up front, in the request thread

    def generate_csv():
        store = _open_run(current_user.id, run_id)
        try:
            columns = {}
            for result, record, _, _ in store.iter_result_records(state):
                row = store._decorate(result, record)
                if state == "error":
                    row["Error"] = row.pop("Target_Error", "Unknown Error")
                for column in row:
                    columns.setdefault(column, None)

            original_columns = list(columns)
            safe_columns = list(spreadsheet_safe_header(original_columns).values())
            output = io.StringIO(newline="")
            writer = csv.DictWriter(output, fieldnames=safe_columns, extrasaction="ignore")
            writer.writeheader()
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)

            for result, record, _, _ in store.iter_result_records(state):
                row = store._decorate(result, record)
                if state == "error":
                    row["Error"] = row.pop("Target_Error", "Unknown Error")
                safe_row = {
                    spreadsheet_safe_cell(key): spreadsheet_safe_cell(value)
                    for key, value in row.items()
                }
                writer.writerow(safe_row)
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)
        finally:
            store.close()

    filename = f"{run_id}_{state}.csv"
    return StreamingResponse(
        stream_in_one_thread(generate_csv),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/api/runs/{run_id}/failures")
def get_failures(
    run_id: str, jobIdx: Optional[int] = None, state: str = "error", search: str = "", errorKey: str = "",
    offset: int = 0, limit: int = 25, current_user=Depends(get_current_user),
) -> Dict[str, Any]:
    """Failed rows (or rows blocked by a failed parent) with their editable source record, plus error groups."""
    if state not in ("error", "blocked"):
        raise HTTPException(status_code=400, detail="state must be 'error' or 'blocked'.")
    offset, limit = max(0, offset), min(max(1, limit), 200)
    store = _open_run(current_user.id, run_id)
    try:
        total, rows = store.failed_rows(jobIdx, state, search.strip(), offset, limit, errorKey)
        return {"success": True, "total": total, "rows": rows, "groups": store.failure_groups(jobIdx)}
    finally:
        store.close()


@router.get("/api/runs/{run_id}/queued")
def get_queued(
    run_id: str, jobIdx: Optional[int] = None, search: str = "", editedOnly: bool = False,
    offset: int = 0, limit: int = 25, current_user=Depends(get_current_user),
) -> Dict[str, Any]:
    """Rows queued for the next Retry / Resume (corrected rows first) with their before/after changes."""
    offset, limit = max(0, offset), min(max(1, limit), 200)
    store = _open_run(current_user.id, run_id)
    try:
        return {"success": True, **store.queued_rows(jobIdx, search.strip(), editedOnly, offset, limit)}
    finally:
        store.close()


class RecordEdit(BaseModel):
    jobIdx: int
    rowIdx: int
    fields: Dict[str, Any]


class EditPayload(BaseModel):
    edits: List[RecordEdit] = Field(..., max_length=500)


class MassUpdatePayload(BaseModel):
    jobIdx: int
    field: str
    value: Any = ""
    errorContains: str = ""
    errorKey: str = ""   # group key from /failures "groups": limits the change to rows with that error pattern


class RowRef(BaseModel):
    jobIdx: int = Field(..., ge=0)
    rowIdx: int = Field(..., ge=0)


class RequeuePayload(BaseModel):
    rows: List[RowRef] = Field(default_factory=list, max_length=1000)
    allMatching: bool = False          # every failed row matching the filter below (all pages)
    jobIdx: Optional[int] = None
    search: str = ""
    errorKey: str = ""

    @model_validator(mode="after")
    def _needs_target(self) -> "RequeuePayload":
        if not self.allMatching and not self.rows:
            raise ValueError("Provide rows or set allMatching.")
        return self


class DiscardPayload(BaseModel):
    rows: List[RowRef] = Field(default_factory=list, max_length=1000)
    allMatching: bool = False          # every queued row matching the filter below (all pages)
    jobIdx: Optional[int] = None
    search: str = ""
    editedOnly: bool = False

    @model_validator(mode="after")
    def _needs_target(self) -> "DiscardPayload":
        if not self.allMatching and not self.rows:
            raise ValueError("Provide rows or set allMatching.")
        return self


@router.patch("/api/runs/{run_id}/records")
def edit_records(run_id: str, payload: EditPayload, current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """Save corrected source values and re-queue those rows; the next Resume / Retry sends them."""
    store = _open_run(current_user.id, run_id)
    try:
        with _edit_lock(store):
            result = store.apply_edits([e.model_dump() for e in payload.edits], _editor(current_user))
        return {"success": True, **result}
    finally:
        store.close()


@router.post("/api/runs/{run_id}/records/requeue")
def requeue_records(run_id: str, payload: RequeuePayload, current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """Move the selected failed rows to 'Ready to retry' unchanged; the next Retry / Resume sends only those (plus corrected rows)."""
    store = _open_run(current_user.id, run_id)
    try:
        with _edit_lock(store):
            if payload.allMatching:
                result = store.requeue_matching(payload.jobIdx, payload.search.strip(), payload.errorKey)
            else:
                result = store.requeue_rows([(r.jobIdx, r.rowIdx) for r in payload.rows])
        return {"success": True, **result}
    finally:
        store.close()


@router.post("/api/runs/{run_id}/records/discard")
def discard_queued_records(run_id: str, payload: DiscardPayload, current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """Take rows out of 'Ready to retry' and put them back in 'Failed' (original error), so they can be edited again."""
    store = _open_run(current_user.id, run_id)
    try:
        with _edit_lock(store):
            if payload.allMatching:
                result = store.discard_matching(payload.jobIdx, payload.search.strip(), payload.editedOnly)
            else:
                result = store.discard_rows([(x.jobIdx, x.rowIdx) for x in payload.rows])
        return {"success": True, **result}
    finally:
        store.close()


@router.post("/api/runs/{run_id}/records/mass-update")
def mass_update_records(run_id: str, payload: MassUpdatePayload, current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """Set one field on EVERY failed row of a job whose error contains `errorContains` (e.g. a restricted picklist value)."""
    store = _open_run(current_user.id, run_id)
    try:
        with _edit_lock(store):
            result = store.mass_update(payload.jobIdx, payload.field, payload.value, payload.errorContains.strip(), _editor(current_user), payload.errorKey)
        return {"success": True, **result}
    finally:
        store.close()


@router.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: str, current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """
    A live run notices the flag at its next segment boundary and stops cleanly. A run with no live socket
    (crashed / interrupted) is marked cancelled immediately. A cancelled run can still be resumed or restarted.
    """
    store = _open_run(current_user.id, run_id)
    try:
        if store.status() in ("completed", "cancelled", "failed", "superseded"):
            raise HTTPException(status_code=409, detail=f"Run is already {store.status()}.")
        store.set_kv("cancel", "1")
        store.set_stop_reason("cancelled", f"Cancelled by {_editor(current_user)}.")
        if store.effective_status() != "running":
            store.set_status("cancelled")
        return {"success": True, "status": store.status()}
    finally:
        store.close()