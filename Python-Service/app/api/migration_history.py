import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.dependencies.auth import get_current_user
from app.services.analytics_service import AnalyticsService
from app.services.audit_service import AuditService
from app.utils.config import supabase
from app.utils.db_retry import execute_with_retry
from app.utils.web_security import ACCESS_COOKIE_NAME

logger = logging.getLogger(__name__)

router = APIRouter()

# PostgREST caps a single response (1000 rows by default) and silently truncates beyond it, which would make the
# dashboard totals under-count for busy users. Everything below pages through the full result set instead.
PAGE_SIZE = 1000

# Only the columns AnalyticsService actually reads -- keeps the payload small (no CSV/PDF URLs etc.).
MIGRATION_ANALYTICS_COLUMNS = (
    "created_at,source_crm,target_crm,target_object,total_records,success_count,error_count,error_summary"
)
VALIDATION_ANALYTICS_COLUMNS = (
    "created_at,source_crm,target_crm,target_object,total_records,valid_count,invalid_count,duplicate_count,error_summary"
)


def _apply_common_filters(
    query,
    source_crm: Optional[str] = None,
    target_crm: Optional[str] = None,
    target_object: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    """Shared filter application for migration_history and validation_history. Every param is optional."""
    if source_crm:
        query = query.eq("source_crm", source_crm.lower())
    if target_crm:
        query = query.eq("target_crm", target_crm.lower())
    if target_object:
        query = query.eq("target_object", target_object)
    if start_date:
        query = query.gte("created_at", start_date)
    if end_date:
        # end_date is a calendar day from the UI (YYYY-MM-DD); push it to the end of that day so rows created
        # ON end_date are included.
        query = query.lte("created_at", f"{end_date}T23:59:59.999999")
    return query


def _fetch_all(table: str, user_id: str, columns: str = "*", **filters: Optional[str]) -> List[Dict[str, Any]]:
    """Every matching row for this user, newest first, fetched page by page (each page retried on connection drops)."""
    rows: List[Dict[str, Any]] = []
    start = 0
    while True:
        query = supabase.table(table).select(columns).eq("user_id", user_id)
        query = _apply_common_filters(query, **filters)
        # Secondary sort on id makes the paging deterministic when several rows share a created_at.
        query = query.order("created_at", desc=True).order("id").range(start, start + PAGE_SIZE - 1)
        batch = execute_with_retry(query).data or []
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            return rows
        start += PAGE_SIZE


@router.get("/api/migration-history")
def get_migration_history(
    current_user=Depends(get_current_user),
    source_crm: str = Query(None),
    target_crm: str = Query(None),
    target_object: str = Query(None),
    start_date: str = Query(None, description="YYYY-MM-DD, inclusive"),
    end_date: str = Query(None, description="YYYY-MM-DD, inclusive"),
):
    try:
        rows = _fetch_all("migration_history", current_user.id,
                          source_crm=source_crm, target_crm=target_crm, target_object=target_object,
                          start_date=start_date, end_date=end_date)
        return {"success": True, "history": rows}
    except Exception as e:
        logger.error("Failed to fetch migration history for user %s (%s).", current_user.id, type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to fetch migration history.")


@router.get("/api/validation-history")
def get_validation_history(
    current_user=Depends(get_current_user),
    source_crm: str = Query(None),
    target_crm: str = Query(None),
    target_object: str = Query(None),
    start_date: str = Query(None, description="YYYY-MM-DD, inclusive"),
    end_date: str = Query(None, description="YYYY-MM-DD, inclusive"),
):
    try:
        rows = _fetch_all("validation_history", current_user.id,
                          source_crm=source_crm, target_crm=target_crm, target_object=target_object,
                          start_date=start_date, end_date=end_date)
        return {"success": True, "history": rows}
    except Exception as e:
        logger.error("Failed to fetch validation history for user %s (%s).", current_user.id, type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to fetch validation history.")


@router.get("/api/analytics/summary")
def get_analytics_summary(
    current_user=Depends(get_current_user),
    source_crm: str = Query(None),
    target_crm: str = Query(None),
    target_object: str = Query(None),
    start_date: str = Query(None, description="YYYY-MM-DD, inclusive"),
    end_date: str = Query(None, description="YYYY-MM-DD, inclusive"),
):
    """Powers the Migration Dashboard: KPI overview, per-object and per-pathway breakdowns, a day-by-day trend and a
    merged top-errors list, computed across completed migrations and validation runs. Aggregation lives in
    AnalyticsService; this route only fetches (filtered, fully paged) and wires."""
    filters = dict(source_crm=source_crm, target_crm=target_crm, target_object=target_object,
                   start_date=start_date, end_date=end_date)
    try:
        migration_rows = _fetch_all("migration_history", current_user.id, MIGRATION_ANALYTICS_COLUMNS, **filters)
        validation_rows = _fetch_all("validation_history", current_user.id, VALIDATION_ANALYTICS_COLUMNS, **filters)
        return {"success": True, **AnalyticsService.build_dashboard(migration_rows, validation_rows)}
    except Exception as e:
        logger.error("Failed to build analytics summary for user %s (%s).", current_user.id, type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to build analytics summary.")


@router.post("/api/migration-history/sync-pending")
def sync_pending_reports(request: Request, current_user=Depends(get_current_user)):
    """Finishes report uploads / history rows that were queued on the server while the network was blocking
    Supabase. Cheap no-op when nothing is queued, so the history page can call it on every load."""
    token = request.cookies.get(ACCESS_COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    try:
        return {"success": True, **AuditService.flush_pending_reports(current_user.id, token)}
    except Exception as e:
        logger.error("Failed to sync pending reports for user %s (%s).", current_user.id, type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to sync pending reports.")