import hmac
import os
from contextlib import closing
from uuid import UUID

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware

if __package__:
    from .hydrate_data import connect_database, database_transaction
    from .hydration_jobs import enqueue_hydration, get_hydration_job, run_daily_hydration_task
else:
    from hydrate_data import connect_database, database_transaction
    from hydration_jobs import enqueue_hydration, get_hydration_job, run_daily_hydration_task

app = FastAPI(title="Nexus Quant API")

# CORS Setup
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_db_connection():
    return connect_database()


def _require_cron_authorization(authorization):
    secret = os.getenv("CRON_SECRET", "")
    if not secret.strip() or secret.strip() == "default-secret-key":
        raise HTTPException(status_code=503, detail="Cron authentication is not configured")
    expected = f"Bearer {secret}".encode("utf-8")
    supplied = (authorization or "").encode("utf-8")
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Unauthorized cron request",
                            headers={"WWW-Authenticate": "Bearer"})

@app.get("/")
def read_root():
    return {"status": "Nexus Quant API is running", "version": "1.0.0"}

@app.get("/api/stocks")
def get_stocks_list():
    """Fetch list of tracked stocks with their latest basic info and backtest summary."""
    try:
        with closing(get_db_connection()) as conn, database_transaction(conn) as cur:
            cur.execute("""
                SELECT 
                    s.symbol, 
                    s.name, 
                    b.latest_signal,
                    b.win_rate
                FROM stock_info s
                LEFT JOIN backtest_results b ON s.symbol = b.symbol
                ORDER BY s.symbol
            """)
            stocks = cur.fetchall()
        return {"data": stocks}
    except Exception:
        raise HTTPException(status_code=503, detail="Stock data is temporarily unavailable") from None

@app.get("/api/stocks/{symbol}")
def get_stock_data(symbol: str):
    """Fetch historical daily quotes and indicator data for a specific stock."""
    try:
        with closing(get_db_connection()) as conn, database_transaction(conn, read_snapshot=True) as cur:
            # Get latest 100 days for charting
            cur.execute("""
                SELECT date, open_price as open, high_price as high, low_price as low, close_price as close, volume
                FROM daily_quotes
                WHERE symbol = %s
                ORDER BY date DESC
                LIMIT 100
            """, (symbol.upper(),))
            quotes = cur.fetchall()
            
            # Reverse to chronological order for charts
            quotes.reverse()
            
            cur.execute("""
                SELECT * FROM backtest_results
                WHERE symbol = %s
            """, (symbol.upper(),))
            backtest = cur.fetchone()
            
        return {
            "symbol": symbol.upper(),
            "quotes": quotes,
            "backtest": backtest
        }
    except Exception:
        raise HTTPException(status_code=503, detail="Stock data is temporarily unavailable") from None


@app.post("/api/cron/update", status_code=202)
def trigger_daily_update(background_tasks: BackgroundTasks, authorization: str | None = Header(None)):
    _require_cron_authorization(authorization)
    try:
        job_id, status = enqueue_hydration(get_db_connection)
    except Exception:
        raise HTTPException(status_code=503, detail="Hydration job storage is temporarily unavailable") from None
    if status == "PENDING":
        background_tasks.add_task(run_daily_hydration_task, job_id, get_db_connection)
    return {"job_id": job_id, "status": status}


@app.get("/api/cron/jobs/{job_id}")
def hydration_job_status(job_id: UUID, authorization: str | None = Header(None)):
    _require_cron_authorization(authorization)
    try:
        job = get_hydration_job(get_db_connection, str(job_id))
    except Exception:
        raise HTTPException(status_code=503, detail="Hydration job storage is temporarily unavailable") from None
    if job is None:
        raise HTTPException(status_code=404, detail="Hydration job not found")
    return job
