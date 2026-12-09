"""Durable coordination for the WebStock background hydration worker."""

import json
import logging
from contextlib import closing
from uuid import uuid4

if __package__:
    from .hydrate_data import TARGET_STOCKS, database_transaction, hydrate_stock
else:
    from hydrate_data import TARGET_STOCKS, database_transaction, hydrate_stock


LOGGER = logging.getLogger(__name__)
JOB_TYPE = "DAILY_DATA_SYNC"
STALE_AFTER_SECONDS = 15 * 60


def _initial_progress():
    return {"processed": 0, "total": len(TARGET_STOCKS), "succeeded": 0, "failed": 0}


def enqueue_hydration(connect):
    with closing(connect()) as conn, database_transaction(conn) as cur:
        # The lock lasts only through the enqueue transaction, including in pooler mode.
        cur.execute("SELECT pg_advisory_xact_lock(842127, 1)")
        cur.execute("""
            UPDATE job_status
               SET status = 'FAILED', error_message = 'worker_interrupted', updated_at = clock_timestamp()
             WHERE job_type = %s AND status = 'IN_PROGRESS'
               AND COALESCE(updated_at, created_at, '-infinity'::timestamptz)
                   <= clock_timestamp() - (%s * interval '1 second')
        """, (JOB_TYPE, STALE_AFTER_SECONDS))
        cur.execute("""
            SELECT job_id, status FROM job_status
             WHERE job_type = %s AND status IN ('PENDING', 'IN_PROGRESS')
             ORDER BY created_at DESC NULLS LAST LIMIT 1
        """, (JOB_TYPE,))
        existing = cur.fetchone()
        if existing:
            return str(existing["job_id"]), existing["status"]

        job_id = str(uuid4())
        cur.execute("""
            INSERT INTO job_status (job_id, job_type, status, progress_details)
            VALUES (%s, %s, 'PENDING', %s)
        """, (job_id, JOB_TYPE, json.dumps(_initial_progress())))
        return job_id, "PENDING"


def _update(conn, job_id, previous, status, progress, error=None):
    with database_transaction(conn) as cur:
        cur.execute("""
            UPDATE job_status SET status = %s, progress_details = %s, error_message = %s,
                                  updated_at = clock_timestamp()
             WHERE job_id = %s AND job_type = %s AND status = %s
        """, (status, json.dumps(progress), error, job_id, JOB_TYPE, previous))
        return cur.rowcount == 1


def run_daily_hydration_task(job_id, connect):
    progress = _initial_progress()
    started = False
    try:
        with closing(connect()) as conn:
            started = _update(conn, job_id, "PENDING", "IN_PROGRESS", progress)
            if not started:
                return
            for stock in TARGET_STOCKS:
                progress["current_stock"] = stock["symbol"]
                if not _update(conn, job_id, "IN_PROGRESS", "IN_PROGRESS", progress):
                    return
                success = hydrate_stock(conn, stock, job_id=job_id)
                progress["processed"] += 1
                progress["succeeded" if success else "failed"] += 1

            progress.pop("current_stock", None)
            if progress["failed"]:
                state = "PARTIAL" if progress["succeeded"] else "FAILED"
                _update(conn, job_id, "IN_PROGRESS", state, progress, "stock_hydration_failed")
            else:
                _update(conn, job_id, "IN_PROGRESS", "COMPLETED", progress)
    except Exception:
        LOGGER.error("webstock_hydration_worker_failed")
        if started:
            try:
                with closing(connect()) as conn:
                    _update(conn, job_id, "IN_PROGRESS", "FAILED", progress, "worker_error")
            except Exception:
                LOGGER.error("webstock_hydration_failure_status_unavailable")


def get_hydration_job(connect, job_id):
    with closing(connect()) as conn, database_transaction(conn) as cur:
        cur.execute("""
            SELECT job_id, status, progress_details, error_message, created_at, updated_at,
                   status = 'IN_PROGRESS' AND COALESCE(updated_at, created_at, '-infinity'::timestamptz)
                       <= clock_timestamp() - (%s * interval '1 second') AS retry_required
              FROM job_status WHERE job_id = %s AND job_type = %s
        """, (STALE_AFTER_SECONDS, job_id, JOB_TYPE))
        job = cur.fetchone()
    if not job:
        return None
    try:
        stored = json.loads(job["progress_details"] or "{}")
    except (ValueError, TypeError):
        stored = {}
    stored = stored if isinstance(stored, dict) else {}
    progress = {key: stored[key] for key in ("processed", "total", "succeeded", "failed")
                if type(stored.get(key)) is int and stored[key] >= 0}
    current = stored.get("current_stock")
    if any(current == stock["symbol"] for stock in TARGET_STOCKS):
        progress["current_stock"] = current
    error = job["error_message"]
    errors = ("worker_interrupted", "stock_hydration_failed", "worker_error")
    return {
        "job_id": str(job["job_id"]), "status": job["status"], "progress": progress,
        "error": error if error in errors else None, "created_at": job["created_at"],
        "updated_at": job["updated_at"], "retry_required": job["retry_required"],
    }
