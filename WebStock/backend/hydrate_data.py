import math
import os
from contextlib import closing, contextmanager

import numpy as np
import pandas as pd
import psycopg2
import yfinance as yf
from dotenv import load_dotenv
from psycopg2.extras import RealDictCursor, execute_values

load_dotenv()

TARGET_STOCKS = [
    {"symbol": "AAPL", "name": "Apple Inc.", "sector": "Technology"},
    {"symbol": "MSFT", "name": "Microsoft Corp.", "sector": "Technology"},
    {"symbol": "TSLA", "name": "Tesla Inc.", "sector": "Consumer Cyclical"},
    {"symbol": "NVDA", "name": "NVIDIA Corp.", "sector": "Technology"},
    {"symbol": "2330.TW", "name": "TSMC", "sector": "Technology"}
]

PRICE_COLUMNS = ["Open", "High", "Low", "Close"]
HISTORY_COLUMNS = [*PRICE_COLUMNS, "Volume"]


def connect_database():
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("database_not_configured")
    return psycopg2.connect(url, connect_timeout=5, cursor_factory=RealDictCursor)


@contextmanager
def database_transaction(conn, *, read_snapshot=False):
    with conn, conn.cursor() as cur:
        if read_snapshot:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute("SET LOCAL statement_timeout = '15s'")
        cur.execute("SET LOCAL lock_timeout = '5s'")
        yield cur


def _validated_history(raw):
    if raw.empty or not isinstance(raw.index, pd.DatetimeIndex) or not raw.columns.is_unique:
        raise ValueError("invalid stock history")
    today = pd.Timestamp.now(tz=raw.index.tz).normalize().tz_localize(None)
    days = raw.index.tz_localize(None).normalize()
    if days.hasnans or not days.is_unique or days.max() > today or (today - days.max()).days > 14:
        raise ValueError("invalid or stale stock history dates")
    values = raw[HISTORY_COLUMNS].apply(pd.to_numeric, errors="coerce")
    prices = values[PRICE_COLUMNS]
    volume = values["Volume"]
    if (not np.isfinite(values.to_numpy(dtype=float, na_value=np.nan)).all()
            or (prices < 0.0001).any().any() or (prices >= 10**11).any().any()
            or (prices["High"] < prices[["Open", "Close"]].max(axis=1)).any()
            or (prices["Low"] > prices[["Open", "Close"]].min(axis=1)).any()
            or (volume < 0).any() or (volume >= 2**63).any() or (volume % 1 != 0).any()):
        raise ValueError("invalid stock history values")
    return values.set_axis(days.rename("Date")).sort_index().reset_index()

def calculate_backtest(df):
    """Calculate a reproducible MA20/MA60 strategy without synthetic metrics."""
    prices = df.sort_values('Date').copy()
    prices['SMA_20'] = prices['Close'].rolling(window=20).mean()
    prices['SMA_60'] = prices['Close'].rolling(window=60).mean()
    prices = prices.dropna(subset=['SMA_20', 'SMA_60'])
    if len(prices) < 2:
        raise ValueError("not enough history for MA20/MA60 backtest")

    signal = (prices['SMA_20'] > prices['SMA_60']).astype(int)
    position = signal.shift(1).fillna(0)
    daily_return = prices['Close'].pct_change().fillna(0)
    turnover = position.diff().abs().fillna(position.abs())
    strategy_return = position * daily_return - turnover * 0.001425
    equity = (1 + strategy_return).cumprod()
    drawdown = equity / equity.cummax() - 1

    entry_price = None
    closed_returns = []
    for idx in range(1, len(prices)):
        if signal.iloc[idx] == 1 and signal.iloc[idx - 1] == 0:
            entry_price = float(prices['Close'].iloc[idx])
        elif signal.iloc[idx] == 0 and signal.iloc[idx - 1] == 1 and entry_price:
            exit_price = float(prices['Close'].iloc[idx])
            closed_returns.append(exit_price / entry_price - 1)
            entry_price = None

    win_rate = (
        sum(value > 0 for value in closed_returns) / len(closed_returns) * 100
        if closed_returns else 0
    )
    latest_signal = 'BUY' if signal.iloc[-1] else 'NEUTRAL'
    return {
        'win_rate': round(win_rate, 2),
        'max_drawdown': round(float(drawdown.min()) * 100, 2),
        'total_return': round((float(equity.iloc[-1]) - 1) * 100, 2),
        'latest_signal': latest_signal,
    }

def hydrate_stock(conn, stock_info, *, job_id=None):
    symbol = stock_info["symbol"]
    try:
        df = _validated_history(yf.Ticker(symbol).history(period="3y", timeout=10))
        metrics = calculate_backtest(df)
        if not all(math.isfinite(metrics[field]) for field in ("win_rate", "max_drawdown", "total_return")):
            raise ValueError("invalid backtest metrics")
    except Exception:
        print(f"[{symbol}] history_or_backtest_unavailable")
        return False

    insert_data = [
        (symbol, day.date(), float(open_), float(high), float(low), float(close), int(volume))
        for day, open_, high, low, close, volume in df.itertuples(index=False, name=None)
    ]
    try:
        with database_transaction(conn) as cur:
            if job_id is not None:
                cur.execute("""
                    SELECT job_id FROM job_status
                    WHERE job_id = %s AND status = 'IN_PROGRESS'
                    FOR UPDATE
                """, (job_id,))
                if not cur.fetchone():
                    return False

            cur.execute("""
                INSERT INTO stock_info (symbol, name, sector)
                VALUES (%s, %s, %s)
                ON CONFLICT (symbol) DO UPDATE
                SET last_updated = CURRENT_TIMESTAMP;
            """, (symbol, stock_info["name"], stock_info["sector"]))
            cur.execute("SELECT 1 FROM daily_quotes WHERE symbol = %s AND date > %s LIMIT 1",
                        (symbol, insert_data[-1][1]))
            if cur.fetchone():
                raise ValueError("source is older than stored quotes")

            execute_values(cur, """
                INSERT INTO daily_quotes (symbol, date, open_price, high_price, low_price, close_price, volume)
                VALUES %s
                ON CONFLICT (symbol, date) DO UPDATE SET
                    open_price = EXCLUDED.open_price,
                    high_price = EXCLUDED.high_price,
                    low_price = EXCLUDED.low_price,
                    close_price = EXCLUDED.close_price,
                    volume = EXCLUDED.volume;
            """, insert_data, page_size=250)
            cur.execute("""
                INSERT INTO backtest_results
                    (symbol, strategy_name, win_rate, max_drawdown, total_return, latest_signal, calculated_at)
                VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (symbol, strategy_name) DO UPDATE
                SET calculated_at = EXCLUDED.calculated_at,
                    win_rate = EXCLUDED.win_rate,
                    max_drawdown = EXCLUDED.max_drawdown,
                    total_return = EXCLUDED.total_return,
                    latest_signal = EXCLUDED.latest_signal;
            """, (
                symbol,
                'MA_Cross_20_60',
                metrics['win_rate'],
                metrics['max_drawdown'],
                metrics['total_return'],
                metrics['latest_signal'],
            ))
    except Exception:
        print(f"[{symbol}] hydration_write_failed")
        return False
    print(f"[{symbol}] hydration_completed")
    return True


def main():
    try:
        with closing(connect_database()) as conn:
            completed = [hydrate_stock(conn, stock) for stock in TARGET_STOCKS]
    except Exception:
        print("database_unavailable")
        return 1
    return 0 if all(completed) else 1


if __name__ == "__main__":
    raise SystemExit(main())
