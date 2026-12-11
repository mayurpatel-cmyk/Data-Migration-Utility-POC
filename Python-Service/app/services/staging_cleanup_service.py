import asyncio
import logging
import os
import re
import time

logger = logging.getLogger(__name__)

BASE_STAGING_DIR = os.path.join(os.getcwd(), "SureShift_staging_databases")
DEFAULT_MAX_AGE_HOURS = 24 * 7
DEFAULT_SWEEP_INTERVAL_SECONDS = 3600  # sweep hourly; deletions still respect max_age_hours
_MIGRATION_UPLOAD_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_MIGRATION_UPLOAD_EXTENSIONS = (".json", ".csv", ".xlsx")


def cleanup_stale_staging_databases(
    base_dir: str = BASE_STAGING_DIR,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
) -> dict:
    """
    Deletes staging .db files older than `max_age_hours` and prunes any
    now-empty {crm}/{object} folders left behind. Safe to call repeatedly or
    concurrently -- a file that disappears mid-scan (e.g. removed by another
    sweep, or downloaded/finished elsewhere) is treated as already-cleaned,
    not an error.
    """
    if not os.path.isdir(base_dir):
        return {"scanned": 0, "deleted": 0, "errors": 0}

    cutoff = time.time() - (max_age_hours * 3600)
    scanned = deleted = errors = 0

    upload_dir = os.path.join(base_dir, "migration_uploads")
    if os.path.isdir(upload_dir):
        with os.scandir(upload_dir) as user_folders:
            for user_folder in user_folders:
                if not user_folder.is_dir():
                    continue
                uploads = {}
                with os.scandir(user_folder.path) as entries:
                    for entry in entries:
                        if not entry.is_file():
                            continue
                        upload_id, extension = os.path.splitext(entry.name)
                        if _MIGRATION_UPLOAD_ID_RE.fullmatch(upload_id) and extension in _MIGRATION_UPLOAD_EXTENSIONS:
                            uploads.setdefault(upload_id, []).append(entry.path)

                for upload_id, paths in uploads.items():
                    scanned += 1
                    try:
                        if max(os.path.getmtime(path) for path in paths) >= cutoff:
                            continue
                        for path in paths:
                            try:
                                os.remove(path)
                                deleted += 1
                            except FileNotFoundError:
                                pass
                        logger.info("Removed stale migration upload: %s", upload_id)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        errors += 1
                        logger.warning("Failed to remove stale migration upload %s: %s", upload_id, exc)

                _prune_if_empty(user_folder.path)
        _prune_if_empty(upload_dir)

    validation_dir = os.path.join(base_dir, "validation_results")
    if os.path.isdir(validation_dir):
        with os.scandir(validation_dir) as user_folders:
            for user_folder in user_folders:
                if not user_folder.is_dir():
                    continue
                with os.scandir(user_folder.path) as entries:
                    for entry in entries:
                        if entry.is_file() and (entry.name.endswith(".progress.json") or entry.name.endswith(".cancel")):
                            try:
                                if entry.stat().st_mtime < cutoff:
                                    os.remove(entry.path)
                            except OSError:
                                pass
                            continue
                        if not entry.is_file() or not entry.name.endswith(".db"):
                            continue
                        scanned += 1
                        try:
                            if entry.stat().st_mtime >= cutoff:
                                continue
                            for suffix in ("", "-wal", "-shm"):
                                try:
                                    os.remove(entry.path + suffix)
                                    deleted += 1
                                except FileNotFoundError:
                                    pass
                            logger.info("Removed stale validation results: %s", entry.name)
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            errors += 1
                            logger.warning("Failed to remove validation results %s: %s", entry.path, exc)
                _prune_if_empty(user_folder.path)
        _prune_if_empty(validation_dir)

    with os.scandir(base_dir) as crm_folders:
        for crm_folder in crm_folders:
            if not crm_folder.is_dir():
                continue

            with os.scandir(crm_folder.path) as obj_folders:
                for obj_folder in obj_folders:
                    if not obj_folder.is_dir():
                        continue

                    with os.scandir(obj_folder.path) as entries:
                        for entry in entries:
                            if not entry.is_file() or not entry.name.endswith(".db"):
                                continue
                            scanned += 1
                            try:

                                stat = entry.stat()
                                created_at = min(stat.st_ctime, stat.st_mtime)
                                if created_at < cutoff:
                                    os.remove(entry.path)
                                    deleted += 1
                                    logger.info("Removed stale staging DB: %s", entry.path)
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                errors += 1
                                logger.warning("Failed to remove %s: %s", entry.path, exc)

                    _prune_if_empty(obj_folder.path)

            _prune_if_empty(crm_folder.path)

    return {"scanned": scanned, "deleted": deleted, "errors": errors}


def _prune_if_empty(dir_path: str) -> None:
    try:
        if not os.listdir(dir_path):
            os.rmdir(dir_path)
    except OSError:
        pass


async def run_staging_cleanup_loop(
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    interval_seconds: float = DEFAULT_SWEEP_INTERVAL_SECONDS,
) -> None:
    """
    Background task: sweeps the staging dir every `interval_seconds` for the
    lifetime of the process, deleting anything older than `max_age_hours`.
    Register as an asyncio task from the app's lifespan/startup hook -- see
    main.py wiring below. A sweep failure is logged and never kills the loop.
    """
    while True:
        try:
            result = cleanup_stale_staging_databases(max_age_hours=max_age_hours)
            if result["deleted"] or result["errors"]:
                logger.info(
                    "Staging cleanup sweep: scanned=%d deleted=%d errors=%d",
                    result["scanned"], result["deleted"], result["errors"],
                )
        except Exception:
            logger.exception("Staging cleanup sweep crashed")
        await asyncio.sleep(interval_seconds)