"""
Daily Supabase connectivity probe, scheduled like staging_cleanup_service.

Checks DNS, the TLS certificate issuer, a small REST call and a 1 MB Storage upload (HTTP/2 and HTTP/1.1) so a
network that blocks / resets / stalls Supabase shows up in the logs BEFORE a migration finishes and its reports
can't be saved. Results go to the log and to `network_probe_results.jsonl`.

Env (all optional):
    NETWORK_PROBE_ENABLED=true|false   default true
    NETWORK_PROBE_TIME=HH:MM           default 11:00
    NETWORK_PROBE_TZ=Asia/Kolkata      default: the server's local time zone
    PROBE_BUCKET=migration_reports     bucket used for the upload test
"""
import asyncio
import json
import logging
import os
import socket
import ssl
import time
from datetime import datetime, timedelta, tzinfo
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import certifi
import httpx

from app.utils.config import SUPABASE_KEY, SUPABASE_URL

logger = logging.getLogger(__name__)

RESULTS_FILE = os.path.join(os.getcwd(), "network_probe_results.jsonl")
MARKER_DIR = os.path.join(os.getcwd(), "network_probe_runs")
DEFAULT_TIME = "11:00"
UPLOAD_BYTES = 1024 * 1024


def _step(steps: List[Dict[str, Any]], name: str, fn: Callable[[], Optional[str]]) -> bool:
    start = time.time()
    try:
        detail = fn()
        ok = True
    except Exception as exc:
        detail, ok = f"{type(exc).__name__}: {exc}", False
    steps.append({"name": name, "ok": ok, "seconds": round(time.time() - start, 2), "detail": detail or ""})
    return ok


def run_probe() -> Dict[str, Any]:
    """Blocking. Runs every check and returns a JSON-serialisable report."""
    host = urlparse(SUPABASE_URL).hostname
    base = SUPABASE_URL.rstrip("/")
    bucket = os.getenv("PROBE_BUCKET", "migration_reports")
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    steps: List[Dict[str, Any]] = []

    def dns() -> str:
        return ", ".join(sorted({i[4][0] for i in socket.getaddrinfo(host, 443)}))

    def tls() -> str:
        ctx = ssl.create_default_context(cafile=certifi.where())
        with socket.create_connection((host, 443), timeout=10) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
            issuer = dict(x[0] for x in s.getpeercert()["issuer"])
            return f"issuer={issuer.get('organizationName') or issuer.get('commonName')}"

    reachable = _step(steps, "DNS", dns) and _step(steps, "TLS handshake", tls)
    if reachable:
        for http2 in (True, False):
            label = "HTTP/2" if http2 else "HTTP/1.1"
            try:
                client = httpx.Client(http2=http2, verify=certifi.where(), timeout=httpx.Timeout(45, connect=15))
            except ImportError:
                steps.append({"name": f"{label} client", "ok": False, "seconds": 0, "detail": "h2 not installed (pip install httpx[http2])"})
                continue
            with client:
                _step(steps, f"{label} REST GET",
                      lambda: f"status {client.get(f'{base}/rest/v1/', headers=headers).status_code}")

                def upload() -> str:
                    path = f"_probe/{int(time.time())}_{'h2' if http2 else 'h1'}.bin"
                    r = client.post(f"{base}/storage/v1/object/{bucket}/{path}", content=os.urandom(UPLOAD_BYTES),
                                    headers={**headers, "content-type": "application/octet-stream", "x-upsert": "true"})
                    if r.status_code < 300:
                        client.delete(f"{base}/storage/v1/object/{bucket}/{path}", headers=headers)
                    # A 4xx means the request got through (e.g. the anon key isn't allowed to write): the network is fine.
                    if r.status_code >= 500:
                        raise RuntimeError(f"server error {r.status_code}")
                    return f"status {r.status_code}"

                _step(steps, f"{label} storage upload (1 MB)", upload)

    return {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": host,
        "healthy": all(s["ok"] for s in steps),
        "steps": steps,
    }


def format_report(report: Dict[str, Any]) -> str:
    lines = [f"Supabase network probe ({report['host']}) -> {'HEALTHY' if report['healthy'] else 'PROBLEMS FOUND'}"]
    for s in report["steps"]:
        lines.append(f"  {'OK  ' if s['ok'] else 'FAIL'}  {s['name']:<34} {s['seconds']:>5.1f}s  {s['detail']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------
def _schedule() -> tuple:
    hh, mm = (int(p) for p in os.getenv("NETWORK_PROBE_TIME", DEFAULT_TIME).split(":"))
    tz_name = os.getenv("NETWORK_PROBE_TZ")
    tz: Optional[tzinfo] = ZoneInfo(tz_name) if tz_name else None
    return hh, mm, tz


def seconds_until_next_run(hh: int, mm: int, tz: Optional[tzinfo], now: Optional[datetime] = None) -> float:
    now = now or datetime.now(tz)  # tz=None -> the server's local time
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _claim_today(tz: Optional[tzinfo]) -> bool:
    """With several gunicorn workers every process runs this loop; whichever creates today's marker first runs the
    probe, the others skip. Also prunes markers older than 30 days."""
    os.makedirs(MARKER_DIR, exist_ok=True)
    today = datetime.now(tz).strftime("%Y-%m-%d")
    try:
        os.close(os.open(os.path.join(MARKER_DIR, today), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    cutoff = time.time() - 30 * 86400
    for name in os.listdir(MARKER_DIR):
        path = os.path.join(MARKER_DIR, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass
    return True


async def run_network_probe_loop() -> None:
    """Background task: runs the probe every day at NETWORK_PROBE_TIME (default 11:00). A failed probe is logged and
    never kills the loop. Register from the app's lifespan/startup hook next to run_staging_cleanup_loop."""
    if os.getenv("NETWORK_PROBE_ENABLED", "true").lower() in ("false", "0", "no"):
        logger.info("Network probe disabled (NETWORK_PROBE_ENABLED=false).")
        return
    hh, mm, tz = _schedule()
    logger.info("Network probe scheduled daily at %02d:%02d %s.", hh, mm, os.getenv("NETWORK_PROBE_TZ") or "(server local time)")

    while True:
        await asyncio.sleep(seconds_until_next_run(hh, mm, tz) + 1)
        try:
            if not _claim_today(tz):
                continue
            report = await asyncio.to_thread(run_probe)
            (logger.info if report["healthy"] else logger.warning)("\n%s", format_report(report))
            with open(RESULTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(report) + "\n")
        except Exception:
            logger.exception("Network probe crashed")