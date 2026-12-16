"""Public market quotes and rankings."""
import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter

from data_provider import DataProvider

router = APIRouter()


@router.get("/market_status")
def market_status():
    is_open = DataProvider.is_market_open()
    tw_tz = timezone(timedelta(hours=8))
    return {"status": "success", "is_open": is_open, "time": datetime.now(tw_tz).isoformat()}


@router.get("/api/rankings")
async def get_rankings():
    data = await asyncio.to_thread(DataProvider.get_rankings)
    return {"status": "success", "data": data}


@router.get("/api/fundamentals/{ticker}")
def get_fundamentals(ticker: str):
    data = DataProvider.get_fundamentals(ticker)
    return {"status": "success", "data": data}


@router.get("/api/chips")
def get_chips():
    data = DataProvider.get_chip_data()
    coverage = data.pop("_coverage", {})
    return {"status": "success" if data else "unavailable", "data": data, "coverage": coverage,
            "unit": "shares", "methodology": "官方單日外資與投信買賣超；不表示連續買超"}


@router.get("/api/stock_names")
def get_stock_names():
    from screener_engine import OPENAPI_CACHE
    return {"status": "success", "data": OPENAPI_CACHE.get("mapping", {})}
