import os
import re
import json
import shutil
import tempfile
import threading
import csv
import logging
from datetime import datetime, timezone
from collections import Counter
from typing import Callable, Iterable, Iterator, Optional
from fpdf import FPDF
from app.utils.config import supabase, make_client
from app.utils.db_retry import call_with_retry, execute_with_retry, is_transient_network_error
from app.utils.csv_safety import spreadsheet_safe_header, spreadsheet_safe_row

logger = logging.getLogger(__name__)

LOGO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets/images")
LOGO_CANDIDATES = ["gemini-svg.svg", "logo.png"]

# Reports that could not be uploaded / saved (blocked or flaky network) are kept here and synced later.
SPOOL_ROOT = os.getenv("REPORT_SPOOL_DIR", os.path.join(os.getcwd(), "pending_reports"))
URL_COLUMNS = {"pdf": "pdf_url", "success_csv": "success_csv_url", "error_csv": "error_csv_url"}
_flush_lock = threading.Lock()


def _safe_segment(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or "unknown"))


def _resolve_logo_path():
    for name in LOGO_CANDIDATES:
        candidate = os.path.join(LOGO_DIR, name)
        if os.path.exists(candidate):
            return candidate
    return None


ERROR_CATEGORIES = [
    ("Duplicate Record", ["duplicate", "already exists", "duplicate_value"]),
    ("Required Field Missing", ["required", "cannot be blank", "is required", "required_field_missing"]),
    ("Invalid Reference / Lookup", ["invalid cross reference", "no matching", "foreign key", "invalid lookup", "reference to a record"]),
    ("Permission / Field-Level Security", ["insufficient access", "permission", "not authorized", "field_custom_validation", "fls", "unable to access"]),
    ("Validation Rule Failed", ["validation rule", "field_custom_validation_exception"]),
    ("Invalid Value / Format", ["invalid", "malformed", "picklist", "invalid_field", "bad format", "value provided"]),
    ("Rate Limit / API Budget", ["rate limit", "request_limit_exceeded", "too many requests", "api limit"]),
    ("Authentication / Session", ["invalid_session_id", "unauthorized", "expired token", "invalid token", "session expired"]),
]


class SureShiftPDF(FPDF):
    """FPDF subclass that draws the SureShift Migration branded header
    (logo + tool name) and footer (page number + copyright) on every page
    automatically, instead of that being drawn by hand once per report."""

    report_title = "Migration Audit Report"

    NAVY = (15, 23, 42)      # matches logo card background (#0F172A)
    CYAN = (6, 182, 212)     # matches logo accent (#06B6D4)
    GRAY = (148, 163, 184)   # matches logo tagline gray (#94A3B8)

    def header(self):
        s = AuditService._sanitize_pdf_text

        self.set_fill_color(*self.NAVY)
        self.rect(0, 0, self.w, 26, style="F")

        logo_path = _resolve_logo_path()
        logo_drawn = False
        logo_w = 0
        if logo_path:
            try:
                logo_h = 18
                logo_w = logo_h * (800 / 300)  # source logo's aspect ratio
                self.image(logo_path, x=8, y=4, h=logo_h)
                logo_drawn = True
            except Exception as exc:
                logger.warning("Could not embed logo at %s (%s) -- falling back to text.", logo_path, type(exc).__name__)
                logo_drawn = False

        title_x = 8 + logo_w + 6 if logo_drawn else 10

        self.set_text_color(255, 255, 255)
        if not logo_drawn:
            self.set_xy(title_x, 5)
            self.set_font("Arial", "B", 16)
            self.cell(0, 8, txt=s("SureShift Migration"), ln=True)
            self.set_x(title_x)

        self.set_xy(title_x, 13)
        self.set_font("Arial", "", 11)
        self.cell(0, 6, txt=s(self.report_title))

        self.set_text_color(0, 0, 0)
        self.set_y(31)

    def footer(self):
        s = AuditService._sanitize_pdf_text
        self.set_y(-18)

        # --- Accent rule ---
        self.set_draw_color(*self.CYAN)
        self.set_line_width(0.6)
        self.line(10, self.get_y(), self.w - 10, self.get_y())
        self.set_line_width(0.2)

        self.set_y(-14)
        self.set_font("Arial", "", 8)
        self.set_text_color(*self.GRAY)

        self.cell(0, 6, txt=s(f"Page {self.page_no()} of {{nb}}"), align="C")

        self.set_y(-9)
        year = datetime.now().year
        self.cell(
            0, 5,
            txt=s(f"\u00a9 {year} SureShift Migration. All rights reserved. | Confidential audit report."),
            align="C",
        )
        self.set_text_color(0, 0, 0)


class AuditService:

    # ==========================================
    # ERROR CATEGORIZATION
    # ==========================================
    @staticmethod
    def categorize_error(error_message: str) -> str:
        msg = (error_message or "").lower()
        for category, keywords in ERROR_CATEGORIES:
            if any(kw in msg for kw in keywords):
                return category
        return "Other API Error"

    @staticmethod
    def build_error_summary(error_data: list, top_n: int = 8) -> list:
        if not error_data:
            return []

        counts = Counter()
        samples = {}
        for err in error_data:
            message = err.get("error") if isinstance(err, dict) else str(err)
            category = AuditService.categorize_error(message)
            counts[category] += 1
            if category not in samples:
                samples[category] = message

        ranked = counts.most_common()
        top = ranked[:top_n]
        rest_count = sum(c for _, c in ranked[top_n:])

        summary = [
            {"category": cat, "count": count, "sample": samples[cat]}
            for cat, count in top
        ]
        if rest_count:
            summary.append({"category": "Other", "count": rest_count, "sample": None})
        return summary

    # ==========================================
    # PDF TEXT SANITIZATION
    # ==========================================
    @staticmethod
    def _sanitize_pdf_text(text) -> str:
        if text is None:
            return ""
        s = str(text)
        replacements = {
            "\u2018": "'", "\u2019": "'",   
            "\u201c": '"', "\u201d": '"',   
            "\u2013": "-", "\u2014": "-",   
            "\u2026": "...",                 
            "\u00a0": " ",                   
        }
        for src, dst in replacements.items():
            s = s.replace(src, dst)
        return s.encode("latin-1", "replace").decode("latin-1")

    # ==========================================
    # EFFECTIVE QUERY RECONSTRUCTION 
    # ==========================================
    @staticmethod
    def _build_effective_query(source_crm: str, target_object: str, extraction_query: str, time_filter: dict = None) -> str:
        query = (extraction_query or "").strip()
        no_query_label = "(no query filter -- CSV export)"

        if not time_filter:
            return query or no_query_label

        try:
            from app.services.time_filter_service import (
                build_salesforce_time_clause, build_zoho_time_clause,
                build_zendesk_time_clause, build_hubspot_time_filters,
                merge_time_clause,
            )

            crm = (source_crm or "").lower()

            if crm == "salesforce":
                time_clause = build_salesforce_time_clause(time_filter)
                if not time_clause:
                    return query or no_query_label
                if query.lower().startswith("select "):
                    return merge_time_clause(query, time_clause, where_kw="WHERE", and_kw="AND")
                where_parts = [p for p in [f"({query})" if query else None, time_clause] if p]
                return f"SELECT * FROM {target_object} WHERE {' AND '.join(where_parts)}"

            elif crm == "zoho":
                time_clause = build_zoho_time_clause(time_filter)
                if not time_clause:
                    return query or no_query_label
                if query.lower().startswith("select "):
                    return merge_time_clause(query, time_clause, where_kw="where", and_kw="and")
                where_parts = [p for p in [f"({query})" if query else None, time_clause] if p]
                return f"select * from {target_object} where {' and '.join(where_parts)}"

            elif crm == "zendesk":
                time_clause = build_zendesk_time_clause(time_filter)
                parts = [p for p in [query, time_clause] if p]
                return " ".join(parts) if parts else no_query_label

            elif crm == "hubspot":
                time_filters = build_hubspot_time_filters(time_filter)
                base = query or "{}"
                return f"{base}  |  time filters: {json.dumps(time_filters)}" if time_filters else base

            else:
                return query or no_query_label

        except Exception:
            logger.warning(
                "[AUDIT] Could not reconstruct effective query for source_crm=%s -- "
                "falling back to raw extraction_query.", source_crm, exc_info=True
            )
            return query or no_query_label

    # ==========================================
    # SHARED STORAGE UPLOAD HELPER
    # ==========================================
    @staticmethod
    def _upload_file(local_path: str, storage_path: str, content_type: str, disposition: str,
                     bucket: str = "migration_reports", max_retries: int = 4) -> str:
        """Uploads with transient-network retries. The file is re-opened on every attempt (a failed attempt may have
        consumed the stream) and `x-upsert` makes a repeated upload of the same path safe."""
        filename = os.path.basename(storage_path)

        def _attempt():
            with open(local_path, "rb") as f:
                supabase.storage.from_(bucket).upload(
                    storage_path,
                    f,
                    file_options={
                        "x-upsert": "true",
                        "content-type": content_type,
                        "content-disposition": f'{disposition}; filename="{filename}"',
                    },
                )

        call_with_retry(_attempt, max_retries=max_retries, base_delay=1.0, label=f"storage upload {storage_path}")
        return supabase.storage.from_(bucket).get_public_url(storage_path)

    @staticmethod
    def _upload_csv(rows: list, fieldnames: list, storage_path: str, bucket: str = "migration_reports") -> str:
        filename = os.path.basename(storage_path)
        tmp_path = os.path.join(tempfile.gettempdir(), filename)

        with open(tmp_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_MINIMAL)
            writer.writerow(spreadsheet_safe_header(fieldnames))
            writer.writerows(spreadsheet_safe_row(row) for row in rows)

        try:
            url = AuditService._upload_file(
                tmp_path, storage_path,
                content_type="text/csv; charset=utf-8",
                disposition="attachment",
                bucket=bucket,
            )
        finally:
            # remove the temp file even when the upload fails (e.g. blocked by a network filter)
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return url

    # ==========================================
    # SCOPED SUPABASE CLIENT
    # ==========================================
    @staticmethod
    def _scoped_client(auth_token: str):
        """Client that sends the user's JWT to PostgREST so RLS policies on the
        history tables see auth.uid(). Uses postgrest.auth() instead of
        auth.set_session(refresh_token=""), which validates/refreshes the session
        client-side and can raise on an empty refresh token."""
        client = make_client()
        client.postgrest.auth(auth_token)
        return client

    @staticmethod
    def _upload_csv_stream(
        rows_factory: Callable[[], Iterable[dict]],
        storage_path: str,
        leading_columns: Optional[list] = None,
        bucket: str = "migration_reports",
    ) -> Optional[str]:
        """Two-pass streaming CSV export: pass 1 collects the column union,
        pass 2 writes. rows_factory must return a fresh iterator on each call
        so large staged sessions never have to be fully held in memory.
        Returns None when there are no rows."""
        leading = list(leading_columns or [])
        columns = list(leading)
        seen = set(columns)
        has_rows = False
        for row in rows_factory():
            has_rows = True
            for key in row.keys():
                if key not in seen:
                    seen.add(key)
                    columns.append(key)
        if not has_rows:
            return None

        filename = os.path.basename(storage_path)
        tmp_path = os.path.join(tempfile.gettempdir(), filename)
        try:
            with open(tmp_path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=columns, quoting=csv.QUOTE_MINIMAL, restval="")
                writer.writerow(spreadsheet_safe_header(columns))
                for row in rows_factory():
                    writer.writerow(spreadsheet_safe_row(row))
            return AuditService._upload_file(
                tmp_path, storage_path,
                content_type="text/csv; charset=utf-8",
                disposition="attachment",
                bucket=bucket,
            )
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    # ==========================================
    # LOCAL SPOOL (survives a blocked / offline network)
    # ==========================================
    @staticmethod
    def _write_csv(rows: list, fieldnames: list, path: str) -> None:
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_MINIMAL)
            writer.writerow(spreadsheet_safe_header(fieldnames))
            writer.writerows(spreadsheet_safe_row(row) for row in rows)

    @staticmethod
    def _is_missing_column_error(exc: Exception) -> bool:
        code = str(getattr(exc, "code", "") or "")
        return code in ("PGRST204", "42703") or "column" in str(exc).lower()

    @staticmethod
    def _insert_history(client, history_row: dict, optional_columns: dict):
        """Inserts the migration_history row (retrying dropped connections) and returns its id.
        Falls back to the standard columns ONLY when the optional run_type columns genuinely don't exist --
        a network error must never be mistaken for a missing column."""
        full = {**history_row, **optional_columns}
        try:
            res = call_with_retry(lambda: client.table("migration_history").insert(full).execute(),
                                  max_retries=4, base_delay=1.0, label="migration_history insert")
        except Exception as exc:
            if is_transient_network_error(exc) or not AuditService._is_missing_column_error(exc):
                raise
            logger.warning("[AUDIT] migration_history has no run_type columns yet (%s); saving the standard row.", type(exc).__name__)
            res = call_with_retry(lambda: client.table("migration_history").insert(history_row).execute(),
                                  max_retries=4, base_delay=1.0, label="migration_history insert (standard)")
        data = getattr(res, "data", None) or []
        return data[0].get("id") if data else None

    @staticmethod
    def _finalize_report(workdir: str, artifacts: list, history_row: dict, optional_columns: dict,
                         auth_token: str, session_id: str) -> dict:
        """Upload every artifact, save the history row, and -- if the network got in the way of either -- keep the
        leftovers in `workdir` with a meta.json so flush_pending_reports() can finish the job later."""
        urls = {"pdf": None, "success_csv": None, "error_csv": None, "pending": False}
        leftovers = []

        for art in artifacts:
            try:
                urls[art["kind"]] = AuditService._upload_file(
                    art["local"], art["storage_path"], art["content_type"], art["disposition"])
                os.remove(art["local"])
            except Exception:
                logger.exception("[AUDIT] Upload of %s failed for session %s after retries -- queued locally.",
                                 art["kind"], session_id)
                leftovers.append(art)

        row = dict(history_row)
        for kind, column in URL_COLUMNS.items():
            row[column] = urls[kind]

        row_id = None
        row_saved = False
        try:
            row_id = AuditService._insert_history(AuditService._scoped_client(auth_token), row, optional_columns)
            row_saved = True
        except Exception:
            logger.exception("[AUDIT] migration_history insert failed for session %s after retries -- queued locally.", session_id)

        if row_saved and not leftovers:
            shutil.rmtree(workdir, ignore_errors=True)
            return urls

        urls["pending"] = True
        meta = {
            "history_row": row,
            "optional_columns": optional_columns,
            "row_saved": row_saved,
            "row_id": row_id,
            "artifacts": leftovers,
            "session_id": session_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(os.path.join(workdir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        return urls

    @staticmethod
    def flush_pending_reports(user_id: str, auth_token: str) -> dict:
        """Finishes uploads / history inserts that were queued while the network was unusable. Safe to call at any
        time (it is a no-op when nothing is queued) and only touches the calling user's own queue."""
        root = os.path.join(SPOOL_ROOT, _safe_segment(user_id))
        result = {"synced": 0, "remaining": 0}
        if not os.path.isdir(root):
            return result
        if not _flush_lock.acquire(blocking=False):  # another flush is already running in this process
            result["remaining"] = len(os.listdir(root))
            return result
        try:
            client = None
            for name in sorted(os.listdir(root)):
                workdir = os.path.join(root, name)
                meta_path = os.path.join(workdir, "meta.json")
                if not os.path.isfile(meta_path):
                    continue
                try:
                    with open(meta_path, encoding="utf-8") as f:
                        meta = json.load(f)

                    for art in list(meta["artifacts"]):
                        if not os.path.exists(art["local"]):
                            meta["artifacts"].remove(art)
                            continue
                        url = AuditService._upload_file(art["local"], art["storage_path"], art["content_type"],
                                                        art["disposition"], max_retries=2)
                        meta["history_row"][URL_COLUMNS[art["kind"]]] = url
                        meta["artifacts"].remove(art)
                        os.remove(art["local"])

                    client = client or AuditService._scoped_client(auth_token)
                    urls_only = {col: meta["history_row"].get(col) for col in URL_COLUMNS.values()}
                    if meta.get("row_saved") and meta.get("row_id"):
                        call_with_retry(lambda: client.table("migration_history").update(urls_only)
                                        .eq("id", meta["row_id"]).execute(), max_retries=2, label="history url update")
                    elif not meta.get("row_saved"):
                        AuditService._insert_history(client, meta["history_row"], meta["optional_columns"])
                    shutil.rmtree(workdir, ignore_errors=True)
                    result["synced"] += 1
                except Exception as exc:
                    logger.warning("[AUDIT] Pending report %s still can't be synced (%s); will try again later.",
                                   name, type(exc).__name__)
                    try:  # keep upload progress so finished artifacts aren't re-sent
                        with open(meta_path, "w", encoding="utf-8") as f:
                            json.dump(meta, f)
                    except Exception:
                        pass
                    result["remaining"] += 1
        finally:
            _flush_lock.release()
        return result

    # ==========================================
    # MIGRATION REPORTS
    # ==========================================
    @staticmethod
    def generate_and_save_reports(user_id: str, session_id: str, source_crm: str, target_crm: str, target_object: str, success_data: list, error_data: list, auth_token: str, extraction_query: str = "", time_filter: dict = None, op_mode: str = "", user_email: str = None, user_name: str = None, migration_mode: str = None, source_mode: str = None, actual_query_used: str = None, run_id: str = None, run_kind: str = "migration", retry_round: int = 0, parent_run_id: str = None, resume_count: int = 0, retry_summary: dict = None, source_object: str = "", skipped_count: int = 0, scope_items: list = None):
        success_count = len(success_data)
        error_count = len(error_data)
        total = success_count + error_count
        skipped_count = max(0, int(skipped_count or 0))
        report_total = total + skipped_count

        urls = {"pdf": None, "success_csv": None, "error_csv": None}
        error_summary = AuditService.build_error_summary(error_data)

        run_timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %I:%M:%S %p UTC")
        migration_mode_display = migration_mode or ("CSV / Excel Upload" if (source_crm or "").lower() == "csv" else "Direct API Sync")

        run_kind = (run_kind or "migration").lower()
        is_retry = run_kind == "retry"
        run_type_label = {
            "migration": "Initial migration",
            "retry": f"RETRY of failed records (round {retry_round or 1}) - not a new migration",
            "restart": "Restarted migration (start over)",
        }.get(run_kind, "Migration")
        run_type_short = {"migration": "Migration", "retry": f"Retry #{retry_round or 1}", "restart": "Restart"}.get(run_kind, "Migration")
        file_id = session_id
        if run_kind == "retry":
            file_id = f"{session_id}_retry{retry_round or 1}"
        elif run_kind == "restart":
            file_id = f"{session_id}_restart_{(run_id or '')[-8:] or 'run'}"

        input_scopes = scope_items or [{
            "source_object": source_object,
            "target_object": target_object,
            "operation_mode": op_mode,
            "source_mode": source_mode,
            "migration_mode": migration_mode_display,
            "actual_query_used": actual_query_used,
            "extraction_query": extraction_query,
            "time_filter": time_filter,
        }]
        report_scopes = []
        for scope in input_scopes:
            scope_source_object = scope.get("source_object") or source_object or ""
            scope_target_object = scope.get("target_object") or target_object
            query = scope.get("actual_query_used") or AuditService._build_effective_query(
                source_crm,
                scope_source_object or scope_target_object,
                scope.get("extraction_query") or "",
                scope.get("time_filter"),
            )
            report_scopes.append({
                "source_object": scope_source_object,
                "target_object": scope_target_object,
                "operation_mode": scope.get("operation_mode") or op_mode,
                "source_mode": scope.get("source_mode") or source_mode,
                "migration_mode": scope.get("migration_mode") or migration_mode_display,
                "effective_query": query,
            })
        if error_count:
            outcome_label = "COMPLETED WITH ERRORS" if success_count else "COMPLETED WITH FAILURES"
            outcome_color = (255, 237, 213) if success_count else (254, 226, 226)
            outcome_text_color = (154, 52, 18) if success_count else (153, 27, 27)
        elif skipped_count:
            outcome_label = "COMPLETED WITH SKIPPED RECORDS"
            outcome_color = (254, 243, 199)
            outcome_text_color = (133, 77, 14)
        else:
            outcome_label = "COMPLETED SUCCESSFULLY"
            outcome_color = (220, 252, 231)
            outcome_text_color = (22, 101, 52)
        success_rate = f"{success_count / total * 100:.1f}%" if total else "N/A"

        # Everything is generated locally FIRST (needs no network); uploading / saving comes afterwards and can fail
        # or be retried later without losing the report.
        workdir = os.path.join(SPOOL_ROOT, _safe_segment(user_id), _safe_segment(file_id))
        os.makedirs(workdir, exist_ok=True)
        artifacts: list = []

        # ==========================================
        # 1. GENERATE & UPLOAD PDF SUMMARY
        # ==========================================
        try:
            s = AuditService._sanitize_pdf_text

            pdf = SureShiftPDF()
            pdf.alias_nb_pages()
            pdf.set_auto_page_break(auto=True, margin=22)
            pdf.add_page()

            # --- OUTCOME ---
            pdf.set_fill_color(*outcome_color)
            pdf.set_text_color(*outcome_text_color)
            pdf.set_font("Arial", "B", 12)
            pdf.cell(0, 10, txt=s(f"  RUN OUTCOME  |  {outcome_label}"), ln=True, fill=True)
            pdf.set_text_color(0, 0, 0)
            pdf.ln(3)

            # --- WATERMARK ---
            pdf.set_font("Arial", "B", 34)
            pdf.set_text_color(240, 240, 240)  # Very light gray
            pdf.text(25, 170, s("SureShift Retry" if is_retry else "SureShift Migration"))
            pdf.set_text_color(0, 0, 0)

            # --- RUN DETAILS ---
            pdf.set_fill_color(245, 245, 245)
            pdf.set_font("Arial", "B", 12)
            pdf.cell(0, 8, txt=s(" Retry Run Details" if is_retry else " Migration Run Details"), ln=True, fill=True)
            pdf.set_font("Arial", "", 10)
            requested_by = user_name or user_email or "Authenticated user"
            pdf.cell(95, 7, txt=s(f"  Requested By: {requested_by}"))
            pdf.cell(95, 7, txt=s(f"  Generated At: {run_timestamp}"), ln=True)
            if user_name and user_email:
                pdf.cell(0, 7, txt=s(f"  User Email: {user_email}"), ln=True)
            pdf.cell(95, 7, txt=s(f"  Operation Mode: {op_mode}"), ln=True)
            pdf.cell(0, 7, txt=s(f"  Run Type: {run_type_label}"), ln=True)
            if run_id:
                pdf.cell(0, 7, txt=s(f"  Run ID: {run_id}"), ln=True)
            if parent_run_id and run_kind in ("retry", "restart"):
                pdf.cell(0, 7, txt=s(f"  {'Retried' if is_retry else 'Replaces'} Run: {parent_run_id}"), ln=True)
            if resume_count:
                pdf.cell(0, 7, txt=s(f"  Resumed After Interruption: {resume_count} time(s)"), ln=True)
            pdf.ln(3)

            if is_retry:
                pdf.set_fill_color(255, 244, 214)
                pdf.set_text_color(138, 83, 0)
                pdf.set_font("Arial", "B", 10)
                pdf.multi_cell(0, 6, txt=s(
                    "  RETRY RUN: this report is for a retry, not a normal migration. Only records that failed earlier "
                    "(or that were corrected) were sent again. Records that succeeded in earlier runs are carried over "
                    "and counted in the totals below."), border=1, fill=True)
                pdf.set_x(pdf.l_margin)
                if retry_summary:
                    pdf.set_font("Arial", "", 10)
                    pdf.multi_cell(0, 6, txt=s(
                        f"  This retry: {retry_summary.get('attempted', 0)} record(s) re-sent, "
                        f"{retry_summary.get('recovered', 0)} recovered, {retry_summary.get('stillFailing', 0)} still failing."),
                        border=1, fill=True)
                    pdf.set_x(pdf.l_margin)
                pdf.set_text_color(0, 0, 0)
                pdf.set_fill_color(245, 245, 245)
                pdf.ln(3)
            pdf.ln(2)

            # --- MIGRATION SCOPE ---
            pdf.set_font("Arial", "B", 12)
            pdf.cell(0, 8, txt=s(" Migration Scope"), ln=True, fill=True)
            pdf.set_font("Arial", "", 10)
            source_system = (source_crm or "Unknown").capitalize()
            target_system = (target_crm or "Unknown").capitalize()
            for index, scope in enumerate(report_scopes):
                scope_source_object = scope["source_object"] or ("Uploaded file / sheet" if source_system.lower() == "csv" else "Not provided")
                scope_target_object = scope["target_object"] or "Not provided"
                prefix = f"{index + 1}. " if len(report_scopes) > 1 else ""
                pdf.set_font("Arial", "B", 10)
                pdf.multi_cell(
                    0, 7,
                    txt=s(f"  {prefix}{source_system} / {scope_source_object}  ->  {target_system} / {scope_target_object}"),
                )
                pdf.set_x(pdf.l_margin)
                pdf.set_font("Arial", "", 9)
                pdf.cell(95, 6, txt=s(f"  Operation: {scope['operation_mode']}"))
                pdf.cell(95, 6, txt=s(f"  Mode: {scope['migration_mode']}"), ln=True)
                if scope["source_mode"]:
                    pdf.cell(0, 6, txt=s(f"  Source Mode: {scope['source_mode']}"), ln=True)
            pdf.ln(5)

            # --- EXECUTION RESULTS ---
            pdf.set_font("Arial", "B", 12)
            pdf.cell(0, 8, txt=s(" Execution Results"), ln=True, fill=True)
            card_gap = 3
            card_width = (pdf.w - pdf.l_margin - pdf.r_margin - card_gap * 3) / 4
            metric_y = pdf.get_y()
            metrics = [
                ("IN SCOPE", report_total, (241, 245, 249), (30, 41, 59)),
                ("SUCCESSFUL", success_count, (220, 252, 231), (22, 101, 52)),
                ("FAILED", error_count, (254, 226, 226), (153, 27, 27)),
                ("SKIPPED", skipped_count, (254, 243, 199), (133, 77, 14)),
            ]
            for index, (label, value, fill_color, text_color) in enumerate(metrics):
                x = pdf.l_margin + index * (card_width + card_gap)
                pdf.set_xy(x, metric_y)
                pdf.set_fill_color(*fill_color)
                pdf.set_text_color(*text_color)
                pdf.set_font("Arial", "B", 8)
                pdf.cell(card_width, 7, txt=s(label), border=1, align="C", fill=True)
                pdf.set_xy(x, metric_y + 7)
                pdf.set_font("Arial", "B", 14)
                pdf.cell(card_width, 11, txt=s(f"{value:,}"), border=1, align="C")
            pdf.set_text_color(0, 0, 0)
            pdf.set_xy(pdf.l_margin, metric_y + 20)
            pdf.set_font("Arial", "", 9)
            pdf.cell(0, 6, txt=s(f"  Success rate among attempted records: {success_rate}"), ln=True)
            pdf.ln(3)

            # --- QUERY SECTION ---
            pdf.set_font("Arial", "B", 12)
            pdf.cell(0, 8, txt=s(" Source Query / Effective Filters"), ln=True, fill=True)
            for index, scope in enumerate(report_scopes):
                if len(report_scopes) > 1:
                    pdf.set_x(pdf.l_margin)
                    pdf.set_font("Arial", "B", 9)
                    pdf.multi_cell(
                        0, 5,
                        txt=s(f"{scope['source_object'] or 'Source'} -> {scope['target_object'] or 'Target'}"),
                    )
                pdf.set_x(pdf.l_margin)
                pdf.set_font("Courier", "", 9)
                pdf.multi_cell(0, 6, txt=s(scope["effective_query"]), border=1)
                pdf.set_x(pdf.l_margin)
                if index < len(report_scopes) - 1:
                    pdf.ln(2)
            pdf.ln(5)

            # --- ERROR SUMMARY TABLE ---
            if error_summary:
                pdf.set_font("Arial", "B", 12)
                pdf.cell(0, 8, txt=s(" Top Error Categories"), ln=True, fill=True)
                
                # Table Header
                pdf.set_font("Arial", "B", 10)
                pdf.set_fill_color(220, 220, 220)
                pdf.cell(140, 7, txt=s("Error Category"), border=1, fill=True)
                pdf.cell(50, 7, txt=s("Count"), border=1, ln=True, align="C", fill=True)
                
                # Table Rows
                pdf.set_font("Arial", "", 10)
                for item in error_summary:
                    pdf.cell(140, 7, txt=s(item['category']), border=1)
                    pdf.cell(50, 7, txt=s(str(item['count'])), border=1, ln=True, align="C")
            else:
                pdf.set_font("Arial", "", 9)
                pdf.multi_cell(0, 6, txt=s("No record-level migration errors were reported."))

            pdf.ln(4)
            pdf.set_font("Arial", "I", 8)
            pdf.set_text_color(100, 116, 139)
            pdf.multi_cell(0, 5, txt=s(
                "This audit summary contains aggregate results only. Review the associated success and error CSV files "
                "for record-level details."
            ))
            pdf.set_text_color(0, 0, 0)

            pdf_filename = f"{file_id}.pdf"
            pdf_path = os.path.join(workdir, pdf_filename)
            pdf.output(pdf_path)
            artifacts.append({"kind": "pdf", "local": pdf_path, "storage_path": f"{user_id}/{pdf_filename}",
                              "content_type": "application/pdf", "disposition": "inline"})
        except Exception:
            logger.exception(
                "[AUDIT] PDF summary generation failed for session %s -- "
                "continuing without it so the history row still gets saved.", session_id
            )

        # ==========================================
        # 2. GENERATE SUCCESS CSV
        # ==========================================
        try:
            if success_count > 0:
                csv_name = f"{file_id}_success.csv"
                csv_path = os.path.join(workdir, csv_name)
                AuditService._write_csv(success_data, list(success_data[0].keys()), csv_path)
                artifacts.append({"kind": "success_csv", "local": csv_path, "storage_path": f"{user_id}/{csv_name}",
                                  "content_type": "text/csv; charset=utf-8", "disposition": "attachment"})
        except Exception:
            logger.exception(
                "[AUDIT] Success CSV generation failed for session %s -- "
                "continuing without it so the history row still gets saved.", session_id
            )

        # ==========================================
        # 3. GENERATE ERROR CSV
        # ==========================================
        try:
            if error_count > 0:
                flat_errors = []
                for err in error_data:
                    flat_rec = dict(err.get("record", {}))
                    flat_rec["Migration_Error_Message"] = err.get("error", "Unknown Error")
                    flat_errors.append(flat_rec)

                # union of keys: records can have different shapes, and DictWriter raises on unknown keys
                fieldnames = ["Migration_Error_Message"]
                for rec in flat_errors:
                    for key in rec:
                        if key not in fieldnames:
                            fieldnames.append(key)
                csv_name = f"{file_id}_error.csv"
                csv_path = os.path.join(workdir, csv_name)
                AuditService._write_csv(flat_errors, fieldnames, csv_path)
                artifacts.append({"kind": "error_csv", "local": csv_path, "storage_path": f"{user_id}/{csv_name}",
                                  "content_type": "text/csv; charset=utf-8", "disposition": "attachment"})
        except Exception:
            logger.exception(
                "[AUDIT] Error CSV generation failed for session %s -- "
                "continuing without it so the history row still gets saved.", session_id
            )

        # ==========================================
        # 4. UPLOAD + SAVE TO DATABASE (retried; queued locally if the network stays unusable)
        # ==========================================
        history_row = {
            "user_id": user_id,
            "session_id": session_id,
            "source_crm": source_crm,
            "target_crm": target_crm,
            "target_object": target_object,
            "total_records": total,
            "success_count": success_count,
            "error_count": error_count,
            "pdf_url": None,
            "success_csv_url": None,
            "error_csv_url": None,
            "error_summary": error_summary,
            "migration_mode": migration_mode_display,
            "source_mode": source_mode,
        }
        optional_columns = {"run_type": run_kind, "retry_round": retry_round or None, "run_id": run_id, "parent_run_id": parent_run_id}

        urls = AuditService._finalize_report(workdir, artifacts, history_row, optional_columns, auth_token, session_id)

        if not urls["pending"]:
            # The network works right now: also finish anything an earlier (blocked) run left behind.
            try:
                AuditService.flush_pending_reports(user_id, auth_token)
            except Exception as exc:
                logger.warning("[AUDIT] Could not flush earlier pending reports (%s).", type(exc).__name__)
        return urls

    # ==========================================
    # VALIDATION REPORTS
    # ==========================================
    @staticmethod
    def generate_and_save_validation_report(
        user_id: str,
        session_id: str,
        source_crm: str,
        target_crm: str,
        target_object: str,
        stats: dict,
        invalid_records: Iterable[dict],
        auth_token: str,
        valid_records_factory: Optional[Callable[[], Iterable[dict]]] = None,
    ):
        """Persists one validation_history row plus both log files:
        - invalid_csv_url: every failed row + Validation_Errors column
        - valid_csv_url:   every passed row (previously never generated)
        invalid_records is a list (needed for error_summary); valid_records_factory
        is a zero-arg callable returning a fresh iterator of valid row dicts."""
        invalid_csv_url = None
        valid_csv_url = None
        invalid_records = list(invalid_records or [])
        error_like = [{"record": rec.get("originalRow", {}), "error": rec.get("errors", "")} for rec in invalid_records]
        error_summary = AuditService.build_error_summary(error_like)

        try:
            if invalid_records:
                def _invalid_rows() -> Iterator[dict]:
                    for rec in invalid_records:
                        flat = dict(rec.get("originalRow", {}))
                        flat.pop("_db_id", None)
                        flat["Validation_Errors"] = rec.get("errors", "")
                        yield flat

                invalid_csv_url = AuditService._upload_csv_stream(
                    _invalid_rows,
                    f"{user_id}/{session_id}_validation_invalid.csv",
                    leading_columns=["Validation_Errors"],
                )
        except Exception:
            logger.exception(
                "[AUDIT] Invalid-records CSV generation/upload failed for session %s -- "
                "continuing without it so the history row still gets saved.", session_id
            )

        try:
            if valid_records_factory is not None and stats.get("valid", 0) > 0:
                def _valid_rows() -> Iterator[dict]:
                    for rec in valid_records_factory():
                        flat = dict(rec)
                        flat.pop("_db_id", None)
                        yield flat

                valid_csv_url = AuditService._upload_csv_stream(
                    _valid_rows,
                    f"{user_id}/{session_id}_validation_valid.csv",
                )
        except Exception:
            logger.exception(
                "[AUDIT] Valid-records CSV generation/upload failed for session %s -- "
                "continuing without it so the history row still gets saved.", session_id
            )

        row = {
            "user_id": user_id,
            "session_id": session_id,
            "source_crm": (source_crm or "").lower(),
            "target_crm": (target_crm or "").lower(),
            "target_object": target_object,
            "total_records": stats.get("total", 0),
            "valid_count": stats.get("valid", 0),
            "invalid_count": stats.get("invalid", 0),
            "duplicate_count": stats.get("duplicates", 0),
            "invalid_csv_url": invalid_csv_url,
            "valid_csv_url": valid_csv_url,
            "error_summary": error_summary,
        }

        scoped_client = AuditService._scoped_client(auth_token)
        AuditService._save_validation_row(scoped_client, session_id, row)

        return {"invalid_csv_url": invalid_csv_url, "valid_csv_url": valid_csv_url, "error_summary": error_summary}

    @staticmethod
    def _save_validation_row(scoped_client, session_id: str, row: dict) -> None:
        table = lambda: scoped_client.table("validation_history")  # noqa: E731
        try:
            execute_with_retry(table().upsert(row, on_conflict="session_id"), max_retries=4, base_delay=1.0)
            return
        except Exception as e:
            error_code = getattr(e, "code", None)
            if error_code != "42P10":
                logger.exception(
                    "[AUDIT] validation_history upsert failed for session %s: %s", session_id, e
                )
                raise
            logger.warning(
                "[AUDIT] validation_history.session_id has no UNIQUE constraint (Postgrest 42P10) -- "
                "falling back to manual select+insert/update for session %s. Add "
                "`ALTER TABLE validation_history ADD CONSTRAINT validation_history_session_id_key "
                "UNIQUE (session_id);` to restore the fast upsert path.",
                session_id,
            )

        existing = execute_with_retry(table().select("id").eq("session_id", session_id).limit(1))
        if existing.data:
            execute_with_retry(table().update(row).eq("session_id", session_id))
        else:
            execute_with_retry(table().insert(row))